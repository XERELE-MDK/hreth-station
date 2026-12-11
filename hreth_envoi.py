#!/usr/bin/env python3
"""HRETH-TECH - file d'attente et envoi des resultats au serveur.

Deux types d'envoi : une « capture » (une feuille, hreth_detect.py) et un « releve »
(une parcelle vue d'en haut, decoupee en cases, hreth_parcelle.py).

Chaque resultat est d'abord enregistre dans une base SQLite sur le Pi (la file d'attente).
L'envoi se fait ensuite, quand le reseau le permet : ce qui n'est pas parti reste dans la file
et repart au cycle suivant. Chaque capture a un identifiant unique (UUID) : si un envoi est
repete apres une coupure, le serveur ne cree pas de doublon (voir API_ENVOI.md).

Uniquement la bibliotheque standard de Python, plus Pillow pour la miniature.

  python3 hreth_envoi.py etat                 # combien de captures en attente / envoyees
  python3 hreth_envoi.py envoyer              # envoyer ce qui est en attente
  python3 hreth_envoi.py envoyer --delai-max 60
"""
import argparse
import configparser
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime

ICI = os.path.dirname(os.path.abspath(__file__))
FICHIER_CONFIG = os.environ.get("HRETH_CONFIG", os.path.join(ICI, "station.ini"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS captures (
    id              TEXT PRIMARY KEY,
    cree_le         TEXT NOT NULL,
    donnees         TEXT NOT NULL,
    miniature       TEXT,
    etat            TEXT NOT NULL DEFAULT 'en_attente',
    tentatives      INTEGER NOT NULL DEFAULT 0,
    derniere_erreur TEXT,
    envoye_le       TEXT,
    type            TEXT NOT NULL DEFAULT 'capture'
);
CREATE INDEX IF NOT EXISTS idx_captures_etat ON captures (etat, cree_le);
"""
# type d'envoi -> (adresse sur le serveur, nom du champ fichier)
ROUTES = {"capture": ("/api/v1/captures/", "miniature"), "releve": ("/api/v1/releves/", "photo")}
# etat : en_attente -> envoye (2xx) ou rejete (400 : a inspecter, ne bloque pas la file)


def lire_config():
    """station.ini (a cote du script), puis variables d'environnement HRETH_URL / HRETH_JETON."""
    c = configparser.ConfigParser()
    c.read_dict({
        "serveur": {"url": "", "jeton": ""},
        "station": {"nom": "HRETH-01"},
        "envoi": {"photos": "maladie", "taille_miniature": "320", "delai_max_s": "120",
                  "delai_requete_s": "30"},
        "stockage": {"dossier": os.path.join(ICI, "captures")},
        # Utilises par hreth_cycle.py (cycle complet de la station)
        "esp32": {"actif": "oui", "port": "/dev/serial0", "vitesse": "115200"},
        "climat": {"source": "gpio"},
        "servos": {"pan_min": "0", "pan_max": "180", "tilt_min": "20", "tilt_max": "140",
                   "inverser_pan": "non", "inverser_tilt": "non"},
        "modele": {"decision": "terrain", "seuil_similarite": ""},
        "balayage": {"depart": "60:50", "colonnes": "3", "lignes": "2", "pas_pan": "20", "pas_tilt": "20",
                     "attente_s": "2.0"},
        "agent": {"actif": "non", "port": "8765", "secret": "", "autorises": "10.42.0.1,127.0.0.1",
                  "images_par_seconde": "5"},
        "cycle": {"positions": "pos0:90:60", "attente_servo_s": "1.5", "eteindre": "non",
                  "delai_envoi_s": "120", "sans_modele": "non"},
        "sms": {"numeros": "", "port": "/dev/ttyAMA5", "vitesse": "9600", "max_par_jour": "1"},
    })
    c.read(FICHIER_CONFIG, encoding="utf-8")
    if os.environ.get("HRETH_URL"):
        c["serveur"]["url"] = os.environ["HRETH_URL"]
    if os.environ.get("HRETH_JETON"):
        c["serveur"]["jeton"] = os.environ["HRETH_JETON"]
    return c


def ouvrir_base(dossier):
    os.makedirs(dossier, exist_ok=True)
    base = sqlite3.connect(os.path.join(dossier, "file_envoi.db"), timeout=10)
    base.row_factory = sqlite3.Row
    base.executescript(SCHEMA)
    colonnes = {c[1] for c in base.execute("PRAGMA table_info(captures)")}
    if "type" not in colonnes:                     # base creee par une version precedente
        base.execute("ALTER TABLE captures ADD COLUMN type TEXT NOT NULL DEFAULT 'capture'")
        base.commit()
    return base


def maintenant():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def faire_miniature(chemin_image, chemin_sortie, taille):
    """Photo reduite (cote max = taille px, JPEG qualite 70) : ~10-25 Ko, envoyable en 2G."""
    from PIL import Image
    with Image.open(chemin_image) as img:
        img = img.convert("RGB")
        img.thumbnail((taille, taille))
        img.save(chemin_sortie, "JPEG", quality=70, optimize=True)
    return chemin_sortie


def ajouter(resultat, chemin_image=None, position=None, temperature_c=None, humidite_pct=None,
            version_modele=None, config=None):
    """Met un resultat de hreth_detect.py dans la file. Renvoie l'identifiant de la capture.

    `resultat` est le dictionnaire produit par hreth_detect.py (classe, nom, confiance, statut,
    duree_ms, image, p_<classe>...). Ne fait aucun acces reseau.
    """
    config = config or lire_config()
    dossier = config["stockage"]["dossier"]
    ident = str(uuid.uuid4())

    donnees = {
        "id": ident,
        "station": config["station"]["nom"],
        "horodatage": maintenant(),
        "position": position,
        "classe": resultat.get("classe"),
        "nom": resultat.get("nom"),
        "confiance": resultat.get("confiance"),
        "statut": resultat.get("statut"),
        "raison": resultat.get("raison") or None,
        "probas": {k[2:]: v for k, v in resultat.items() if k.startswith("p_") and v is not None},
        "controle_feuille": {k: resultat[k] for k in ("part_vegetale", "coherence", "luminosite",
                                                      "nettete") if resultat.get(k) is not None} or None,
        "duree_ms": resultat.get("duree_ms"),
        "temperature_c": temperature_c,
        "humidite_pct": humidite_pct,
        "image": resultat.get("image"),
        "version_modele": version_modele,
    }

    # Miniature seulement si elle sera envoyee (reglage [envoi] photos)
    politique = config["envoi"]["photos"].strip().lower()
    veut_photo = politique == "toutes" or (politique == "maladie" and donnees["statut"] == "maladie")
    miniature = None
    if veut_photo and chemin_image and os.path.exists(chemin_image):
        dossier_mini = os.path.join(dossier, "miniatures")
        os.makedirs(dossier_mini, exist_ok=True)
        try:
            miniature = faire_miniature(chemin_image, os.path.join(dossier_mini, f"{ident}.jpg"),
                                        config["envoi"].getint("taille_miniature"))
        except Exception as e:                     # une photo illisible ne doit pas bloquer le cycle
            print(f"[envoi] miniature impossible : {e}", file=sys.stderr)

    with ouvrir_base(dossier) as base:
        base.execute("INSERT INTO captures (id, cree_le, donnees, miniature) VALUES (?, ?, ?, ?)",
                     (ident, donnees["horodatage"], json.dumps(donnees, ensure_ascii=False), miniature))
    return ident


def ajouter_releve(donnees, chemin_photo=None, config=None):
    """Met un releve de parcelle (deja construit par hreth_parcelle.py) dans la file.
    `chemin_photo` : la photo reduite a envoyer avec le releve. Aucun acces reseau."""
    config = config or lire_config()
    donnees = dict(donnees)
    donnees.setdefault("id", str(uuid.uuid4()))
    donnees.setdefault("station", config["station"]["nom"])
    donnees.setdefault("horodatage", maintenant())
    donnees["type"] = "releve"
    photo = chemin_photo if chemin_photo and os.path.exists(chemin_photo) else None
    with ouvrir_base(config["stockage"]["dossier"]) as base:
        base.execute("INSERT INTO captures (id, cree_le, donnees, miniature, type) VALUES (?, ?, ?, ?, ?)",
                     (donnees["id"], donnees["horodatage"], json.dumps(donnees, ensure_ascii=False),
                      photo, "releve"))
    return donnees["id"]


def _multipart(champs, fichiers):
    """Corps multipart/form-data, sans dependance externe."""
    limite = uuid.uuid4().hex
    corps = bytearray()
    for nom, valeur in champs.items():
        corps += (f'--{limite}\r\nContent-Disposition: form-data; name="{nom}"\r\n\r\n').encode()
        corps += valeur.encode("utf-8") + b"\r\n"
    for nom, (nom_fichier, contenu, type_mime) in fichiers.items():
        corps += (f'--{limite}\r\nContent-Disposition: form-data; name="{nom}"; '
                  f'filename="{nom_fichier}"\r\nContent-Type: {type_mime}\r\n\r\n').encode()
        corps += contenu + b"\r\n"
    corps += f"--{limite}--\r\n".encode()
    return bytes(corps), f"multipart/form-data; boundary={limite}"


def _poster(url, jeton, donnees_json, fichier, delai, type_envoi="capture"):
    """Envoie une capture ou un releve. Renvoie le code HTTP ; leve OSError si le reseau
    ne repond pas."""
    adresse, champ_fichier = ROUTES[type_envoi]
    fichiers = {}
    if fichier and os.path.exists(fichier):
        with open(fichier, "rb") as f:
            fichiers[champ_fichier] = (os.path.basename(fichier), f.read(), "image/jpeg")
    corps, type_contenu = _multipart({"donnees": donnees_json}, fichiers)
    requete = urllib.request.Request(
        url.rstrip("/") + adresse, data=corps, method="POST",
        headers={"Content-Type": type_contenu, "Authorization": f"Token {jeton}",
                 "User-Agent": "hreth-station/1"})
    try:
        with urllib.request.urlopen(requete, timeout=delai) as reponse:
            return reponse.status
    except urllib.error.HTTPError as e:            # le serveur a repondu, avec un code d'erreur
        return e.code


def envoyer(delai_max=None, config=None):
    """Envoie les captures en attente, des plus anciennes aux plus recentes, en temps limite.

    S'arrete a la premiere panne reseau ou serveur : inutile d'insister, on reessaiera au
    prochain cycle. Renvoie un resume {envoyees, rejetees, restantes, arret}.
    """
    config = config or lire_config()
    url, jeton = config["serveur"]["url"].strip(), config["serveur"]["jeton"].strip()
    delai_max = delai_max if delai_max is not None else config["envoi"].getfloat("delai_max_s")
    delai_requete = config["envoi"].getfloat("delai_requete_s")
    resume = {"envoyees": 0, "rejetees": 0, "restantes": 0, "arret": None}

    with ouvrir_base(config["stockage"]["dossier"]) as base:
        if not url or not jeton:
            resume["arret"] = "pas de serveur configuré (station.ini)"
        else:
            fin = time.monotonic() + delai_max
            lignes = base.execute("SELECT id, donnees, miniature, type FROM captures "
                                  "WHERE etat = 'en_attente' ORDER BY cree_le, rowid").fetchall()
            for ligne in lignes:
                restant = fin - time.monotonic()
                if restant < 5:
                    resume["arret"] = "délai d'envoi écoulé"
                    break
                try:
                    code = _poster(url, jeton, ligne["donnees"], ligne["miniature"],
                                   min(delai_requete, restant), ligne["type"])
                except OSError as e:               # pas de reseau, delai depasse, serveur eteint
                    code, erreur = None, f"réseau : {e}"
                else:
                    erreur = f"HTTP {code}"

                if code in (200, 201):
                    base.execute("UPDATE captures SET etat = 'envoye', envoye_le = ?, "
                                 "tentatives = tentatives + 1, derniere_erreur = NULL WHERE id = ?",
                                 (maintenant(), ligne["id"]))
                    base.commit()                  # tout de suite : une coupure ne fait pas renvoyer
                    resume["envoyees"] += 1
                    continue
                base.execute("UPDATE captures SET tentatives = tentatives + 1, derniere_erreur = ? "
                             "WHERE id = ?", (erreur, ligne["id"]))
                if code == 400:                    # donnees refusees : on ne bloque pas la file
                    base.execute("UPDATE captures SET etat = 'rejete' WHERE id = ?", (ligne["id"],))
                    base.commit()
                    resume["rejetees"] += 1
                    continue
                if code in (401, 403):
                    resume["arret"] = "jeton refusé par le serveur"
                else:
                    resume["arret"] = erreur       # reseau ou 5xx : on reessaiera au prochain cycle
                break
            base.commit()
        resume["restantes"] = base.execute(
            "SELECT COUNT(*) FROM captures WHERE etat = 'en_attente'").fetchone()[0]
    return resume


def etat(config=None):
    config = config or lire_config()
    with ouvrir_base(config["stockage"]["dossier"]) as base:
        compte = dict(base.execute("SELECT etat, COUNT(*) FROM captures GROUP BY etat").fetchall())
        derniere = base.execute("SELECT derniere_erreur FROM captures WHERE etat = 'en_attente' "
                                "AND derniere_erreur IS NOT NULL ORDER BY cree_le DESC LIMIT 1").fetchone()
    return {"en_attente": compte.get("en_attente", 0), "envoye": compte.get("envoye", 0),
            "rejete": compte.get("rejete", 0), "derniere_erreur": derniere[0] if derniere else None}


def main():
    p = argparse.ArgumentParser(description="File d'attente et envoi des résultats (HRETH-TECH)")
    sous = p.add_subparsers(dest="commande", required=True)
    sous.add_parser("etat", help="nombre de captures en attente, envoyées, rejetées")
    e = sous.add_parser("envoyer", help="envoyer les captures en attente")
    e.add_argument("--delai-max", type=float, help="secondes au maximum (défaut : station.ini)")
    a = p.parse_args()
    if a.commande == "etat":
        print(json.dumps(etat(), ensure_ascii=False))
    else:
        print(json.dumps(envoyer(a.delai_max), ensure_ascii=False))


if __name__ == "__main__":
    main()
