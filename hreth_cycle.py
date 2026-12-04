#!/usr/bin/env python3
"""HRETH-TECH - le cycle complet de la station, lancé par systemd quand l'ESP32 allume le Pi.

  1. heure (DS3231) vérifiée, puis donnée à l'ESP32 ;
  2. climat des dernières 24 h demandé à l'ESP32 (une mesure toutes les 15 min) ;
  3. pour chaque position de la caméra : servos par l'ESP32, photo, relevé de la parcelle ;
  4. envoi de la file au serveur (temps limité) ;
  5. si une parcelle est « rouge » : buzzer et SMS (au plus N par jour) ;
  6. « terminé » à l'ESP32 (liaison série + fil GPIO17), puis arrêt propre du Pi.

Chaque étape est protégée : une panne (ESP32 muet, pas de réseau, SIM800L absent) est notée
dans le journal mais n'empêche jamais d'aller jusqu'au « terminé ». Si le Pi plante quand même,
l'ESP32 coupe tout au bout de 8 minutes.

  python3 hreth_cycle.py                       # le vrai cycle (réglages : station.ini)
  python3 hreth_cycle.py --image essai.jpg --sans-esp32 --sans-sms --ne-pas-eteindre   # essai
"""
import argparse
import csv
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime

import hreth_envoi
import hreth_parcelle
from materiel import buzzer, climat as capteur_climat, horloge
from materiel.esp32 import ESP32, resume_climat, signal_termine
from materiel.gsm import GSM, texte_gsm

ICI = os.path.dirname(os.path.abspath(__file__))
journal = logging.getLogger("hreth.cycle")


def oui(valeur: str) -> bool:
    return str(valeur).strip().lower() in ("oui", "yes", "true", "1", "on")


def lire_positions(texte: str) -> list[tuple[str, int, int]]:
    """« pos0:90:60, pos1:60:60 » -> [("pos0", 90, 60), ("pos1", 60, 60)] (nom:pan:tilt)."""
    positions = []
    for morceau in texte.replace(";", ",").split(","):
        if morceau.strip():
            nom, pan, tilt = (x.strip() for x in morceau.split(":"))
            positions.append((nom, int(pan), int(tilt)))
    return positions


def enregistrer_meteo(dossier: str, mesures: list[dict]) -> int:
    """Ajoute les mesures de l'ESP32 à captures/meteo.csv, sans doublon (à la minute près)."""
    chemin = os.path.join(dossier, "meteo.csv")
    deja = set()
    if os.path.exists(chemin):
        with open(chemin, newline="", encoding="utf-8") as f:
            deja = {ligne["horodatage"][:16] for ligne in csv.DictReader(f)}
    nouvelles = [m for m in mesures if m["horodatage"].isoformat(timespec="minutes")[:16] not in deja]
    nouveau_fichier = not os.path.exists(chemin)
    with open(chemin, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if nouveau_fichier:
            w.writerow(["horodatage", "temperature_c", "humidite_pct"])
        for m in nouvelles:
            w.writerow([m["horodatage"].isoformat(timespec="minutes"), m["t"], m["h"]])
    return len(nouvelles)


def sms_autorise(dossier: str, maximum: int, aujourdhui: str) -> bool:
    """Au plus `maximum` SMS par jour : un agriculteur qui reçoit trop d'alertes finit par les ignorer."""
    chemin = os.path.join(dossier, "etat_sms.json")
    try:
        etat = json.load(open(chemin, encoding="utf-8"))
    except (OSError, ValueError):
        etat = {}
    return etat.get("jour") != aujourdhui or etat.get("nombre", 0) < maximum


def noter_sms(dossier: str, aujourdhui: str) -> None:
    chemin = os.path.join(dossier, "etat_sms.json")
    try:
        etat = json.load(open(chemin, encoding="utf-8"))
    except (OSError, ValueError):
        etat = {}
    nombre = etat.get("nombre", 0) + 1 if etat.get("jour") == aujourdhui else 1
    json.dump({"jour": aujourdhui, "nombre": nombre}, open(chemin, "w", encoding="utf-8"))


def message_alerte(station: str, releve: dict) -> str:
    r = releve["resume"]
    zone = (r.get("zones_prioritaires") or [{}])[0]
    quoi = zone.get("nom") or ("feuillage qui jaunit" if zone.get("statut") != "maladie" else "maladie")
    quand = datetime.fromisoformat(releve["horodatage"])
    return texte_gsm(f"HRETH {station}: RISQUE ELEVE {r.get('score_max')}/100. "
                     f"Zone ligne {zone.get('ligne', 0) + 1} col {zone.get('colonne', 0) + 1} "
                     f"({quoi}), camera {releve.get('position') or '-'}, {quand:%d/%m %H:%M}. "
                     f"Voir le site HRETH.")


def executer_cycle(config, esp=None, gsm=None, image=None, photographe=None, sonner=None,
                   termine_fil=None, eteindre=None, sans_modele=None, lire_climat_gpio=None) -> dict:
    """Le cycle, avec le matériel injectable (les tests passent des faux)."""
    dossier = config["stockage"]["dossier"]
    os.makedirs(dossier, exist_ok=True)
    station = config["station"]["nom"]
    cyc = config["cycle"]
    sans_modele = oui(cyc.get("sans_modele", "non")) if sans_modele is None else sans_modele
    debut = time.monotonic()
    bilan = {"debut": horloge.maintenant().isoformat(timespec="seconds"), "station": station,
             "erreurs": [], "releves": [], "sms": None, "envoi": None, "climat": None}

    def etape(nom, fonction, *args, **kwargs):
        try:
            return fonction(*args, **kwargs)
        except Exception as e:                      # une panne n'arrête jamais le cycle
            journal.exception("étape « %s » en échec", nom)
            bilan["erreurs"].append(f"{nom} : {e}")
            return None

    # 1. Heure
    maintenant = horloge.maintenant()
    fiable = horloge.heure_fiable(maintenant)
    if not fiable:
        bilan["erreurs"].append(f"heure non fiable ({maintenant:%Y-%m-%d}) : pile de la DS3231 ?")
    if esp is not None:
        etape("bonjour ESP32", esp.bonjour)
        if fiable:
            etape("heure ESP32", esp.regler_heure, maintenant)

    # 2. Climat des 24 dernières heures
    climat = None
    if esp is not None:
        reponse = etape("météo ESP32", esp.meteo)
        if reponse:
            climat = resume_climat(reponse, maintenant)
            etape("meteo.csv", enregistrer_meteo, dossier, climat["mesures"])
            bilan["climat"] = {k: v for k, v in climat.items() if k != "mesures"}
    # Capteur DHT22 branché directement sur le Pi (GPIO4) : une mesure au moment du cycle
    source = config["climat"].get("source", "gpio") if "climat" in config else "gpio"
    if climat is None and source == "gpio":
        mesure = etape("climat DHT22 (GPIO)", lire_climat_gpio or capteur_climat.lire_dht)
        if mesure:
            climat = {**mesure, "mesures": []}
            bilan["climat"] = dict(mesure)

    # 3. Un relevé par position de la caméra
    complets = {}                                   # position -> relevé complet (pour le SMS)
    for nom, pan, tilt in lire_positions(cyc["positions"]):
        if esp is not None:
            if etape(f"servos {nom}", esp.servo, pan, tilt) is not None:
                time.sleep(float(cyc["attente_servo_s"]))          # laisser la caméra se stabiliser
        resultat = etape(f"relevé {nom}", hreth_parcelle.faire_releve, position=nom, image=image,
                         temperature=climat["temperature_c"] if climat else None,
                         humidite=climat["humidite_pct"] if climat else None, climat_24h=climat,
                         dossier=dossier, sans_modele=sans_modele, photographe=photographe)
        if resultat:
            r = resultat["releve"]
            complets[nom] = r
            bilan["releves"].append({"position": nom, "niveau": r["resume"]["niveau"],
                                     "score_max": r["resume"]["score_max"],
                                     "exploitable": r["controle"]["exploitable"], "id": r["id"]})

    # 4. Envoi au serveur (temps limité : l'ESP32 coupe à 8 min)
    bilan["envoi"] = etape("envoi", hreth_envoi.envoyer, float(cyc["delai_envoi_s"]), config)

    # 5. Alerte locale : buzzer + SMS si une parcelle est rouge
    rouges = [x for x in bilan["releves"] if x["niveau"] == "rouge" and x["exploitable"]]
    if rouges:
        etape("buzzer", sonner or buzzer.sonner)
        numeros = [n.strip() for n in config["sms"]["numeros"].split(",") if n.strip()]
        aujourdhui = maintenant.strftime("%Y-%m-%d")
        if not numeros:
            bilan["sms"] = "aucun numéro dans station.ini"
        elif gsm is None:
            bilan["sms"] = "SIM800L non utilisé"
        elif not sms_autorise(dossier, int(config["sms"]["max_par_jour"]), aujourdhui):
            bilan["sms"] = "limite de SMS du jour atteinte"
        else:
            pire = max(rouges, key=lambda x: x["score_max"] or 0)
            texte = message_alerte(station, complets[pire["position"]])
            envoyes = []
            for numero in numeros:
                try:
                    gsm.envoyer_sms(numero, texte)
                    envoyes.append(numero)
                except Exception as e:
                    journal.exception("SMS vers %s en échec", numero)
                    bilan["erreurs"].append(f"SMS {numero} : {e}")
            if envoyes:
                noter_sms(dossier, aujourdhui)
            bilan["sms"] = {"texte": texte, "numeros": envoyes}

    # 6. « Terminé » : liaison série ET fil (secours), puis arrêt
    if esp is not None:
        etape("terminé (série)", esp.termine)
    etape("terminé (fil)", termine_fil or signal_termine)
    bilan["duree_s"] = round(time.monotonic() - debut, 1)
    with open(os.path.join(dossier, "cycles.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(bilan, ensure_ascii=False, default=str) + "\n")
    journal.info("cycle terminé en %.1f s : %d relevé(s), %d erreur(s)", bilan["duree_s"],
                 len(bilan["releves"]), len(bilan["erreurs"]))

    if eteindre if eteindre is not None else oui(cyc["eteindre"]):
        journal.info("arrêt du Pi")
        subprocess.run(["sudo", "-n", "shutdown", "-h", "now"], check=False)
    return bilan


def main():
    p = argparse.ArgumentParser(description="Cycle complet de la station HRETH-TECH")
    p.add_argument("--image", help="analyser cette image au lieu de prendre des photos (essai)")
    p.add_argument("--sans-esp32", action="store_true", help="ne pas parler à l'ESP32")
    p.add_argument("--sans-sms", action="store_true", help="ne pas utiliser le SIM800L")
    p.add_argument("--ne-pas-eteindre", action="store_true", help="laisser le Pi allumé à la fin")
    a = p.parse_args()

    config = hreth_envoi.lire_config()
    dossier = config["stockage"]["dossier"]
    os.makedirs(dossier, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(os.path.join(dossier, "hreth.log"), encoding="utf-8"),
                                  logging.StreamHandler(sys.stdout)])

    esp = gsm = None
    if not a.sans_esp32 and oui(config["esp32"]["actif"]):
        try:
            esp = ESP32(config["esp32"]["port"], int(config["esp32"]["vitesse"]))
        except Exception as e:
            journal.error("ESP32 injoignable (%s) : cycle sans servos ni météo", e)
    if not a.sans_sms and config["sms"]["numeros"].strip():
        try:
            gsm = GSM(config["sms"]["port"], int(config["sms"]["vitesse"]))
        except Exception as e:
            journal.error("SIM800L injoignable (%s) : pas de SMS", e)

    bilan = executer_cycle(config, esp=esp, gsm=gsm, image=a.image,
                           eteindre=False if a.ne_pas_eteindre else None)
    print(json.dumps(bilan, ensure_ascii=False, default=str))
    for m in (esp, gsm):
        if m is not None:
            m.fermer()


if __name__ == "__main__":
    main()
