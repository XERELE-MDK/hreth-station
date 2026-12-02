"""Le cycle complet avec un faux ESP32 et un faux SIM800L."""
import json
import os
import sqlite3

from conftest import FauxESP32, FauxGSM

import hreth_cycle
import hreth_parcelle


def lancer(config, esp, gsm, image):
    fil = []
    bilan = hreth_cycle.executer_cycle(config, esp=esp, gsm=gsm, image=image, sonner=lambda: True,
                                       termine_fil=lambda: fil.append("fil"), eteindre=False)
    return bilan, fil


def releves_en_file(config):
    base = sqlite3.connect(os.path.join(config["stockage"]["dossier"], "file_envoi.db"))
    return base.execute("SELECT COUNT(*) FROM captures WHERE type = 'releve'").fetchone()[0]


def test_lire_positions():
    assert hreth_cycle.lire_positions("pos0:90:60, pos1:60:50") == [("pos0", 90, 60), ("pos1", 60, 50)]


def test_risque_climat_avec_heures_humides():
    assert hreth_parcelle.risque_climat(27, 60, heures_humides=12) == 1.0
    assert hreth_parcelle.risque_climat(27, 95, heures_humides=1) == 0.1   # l'historique prime
    assert hreth_parcelle.risque_climat(35, None, heures_humides=12) == 0.5
    assert hreth_parcelle.risque_climat(27, None) is None


def test_cycle_complet_parcelle_rouge(config, parcelle_jaunie):
    esp, gsm = FauxESP32(humidite=95), FauxGSM()
    bilan, fil = lancer(config, esp, gsm, parcelle_jaunie)

    assert bilan["erreurs"] == []
    assert [a[0] for a in esp.appels] == ["bonjour", "heure", "meteo", "servo", "servo", "termine"]
    assert ("servo", 60, 50) in esp.appels
    assert bilan["climat"]["heures_humides_24h"] == 12.0           # 48 mesures x 15 min
    assert [r["niveau"] for r in bilan["releves"]] == ["rouge", "rouge"]
    assert releves_en_file(config) == 2
    numero, texte = gsm.sms[0]
    assert numero == "+22212345678" and texte.startswith("HRETH HRETH-TEST: RISQUE ELEVE")
    assert texte.isascii() and len(texte) <= 160
    assert fil == ["fil"]

    dossier = config["stockage"]["dossier"]
    meteo = open(os.path.join(dossier, "meteo.csv"), encoding="utf-8").read().splitlines()
    assert len(meteo) == 97                                         # en-tête + 96 mesures
    releve = json.load(open(next(os.path.join(dossier, "releves", f)
                                 for f in os.listdir(os.path.join(dossier, "releves")) if f.endswith("_pos0.json"))))
    assert releve["meteo"]["heures_humides_24h"] == 12.0 and releve["meteo"]["risque_climat"] == 1.0
    assert json.loads(open(os.path.join(dossier, "cycles.jsonl")).readline())["station"] == "HRETH-TEST"


def test_un_seul_sms_par_jour_et_meteo_sans_doublon(config, parcelle_jaunie):
    gsm = FauxGSM()
    lancer(config, FauxESP32(), gsm, parcelle_jaunie)
    bilan, _ = lancer(config, FauxESP32(), gsm, parcelle_jaunie)
    assert len(gsm.sms) == 1
    assert bilan["sms"] == "limite de SMS du jour atteinte"
    meteo = open(os.path.join(config["stockage"]["dossier"], "meteo.csv")).read().splitlines()
    assert len(meteo) == 97                                         # les mêmes mesures ne sont pas doublées


def test_parcelle_verte_pas_d_alerte(config, parcelle_verte):
    gsm = FauxGSM()
    bilan, _ = lancer(config, FauxESP32(humidite=60), gsm, parcelle_verte)
    assert all(r["niveau"] == "vert" for r in bilan["releves"])
    assert gsm.sms == [] and bilan["sms"] is None


def test_esp32_en_panne_le_cycle_va_quand_meme_au_bout(config, parcelle_jaunie):
    esp = FauxESP32(en_panne=True)
    bilan, fil = lancer(config, esp, FauxGSM(), parcelle_jaunie)
    assert len(bilan["releves"]) == 2                               # photos faites sans servos ni météo
    assert bilan["climat"] is None
    assert releves_en_file(config) == 2
    assert any("météo ESP32" in e for e in bilan["erreurs"])
    assert ("termine",) in esp.appels and fil == ["fil"]            # « terminé » tenté par les deux voies


def test_sans_numero_pas_de_sms(config, parcelle_jaunie):
    config["sms"]["numeros"] = ""
    bilan, _ = lancer(config, FauxESP32(), FauxGSM(), parcelle_jaunie)
    assert bilan["sms"] == "aucun numéro dans station.ini"


def test_photo_inexploitable_sans_niveau_ni_alerte(config, tmp_path):
    """Photo de nuit avec un peu de feuillage jaune : aucun score, aucun niveau, ni buzzer ni SMS."""
    import numpy as np
    from PIL import Image
    a = np.full((896, 1120, 3), (12, 10, 8), np.float32)
    a[300:420, 400:560] = (60, 62, 25)                    # une tache jaunâtre très sombre
    chemin = tmp_path / "nuit.jpg"
    Image.fromarray(a.astype("uint8")).save(chemin)
    gsm, bips = FauxGSM(), []
    bilan = hreth_cycle.executer_cycle(config, esp=FauxESP32(), gsm=gsm, image=str(chemin),
                                       sonner=lambda: bips.append(1), termine_fil=lambda: None, eteindre=False)
    assert all(not r["exploitable"] and r["niveau"] is None and r["score_max"] is None for r in bilan["releves"])
    assert gsm.sms == [] and bips == [] and bilan["sms"] is None
