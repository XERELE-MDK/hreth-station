#!/usr/bin/env python3
"""HRETH-TECH - detection des maladies de la tomate sur Raspberry Pi 4.

Prend une photo avec la camera (ou lit une image), verifie qu'elle montre bien une feuille,
la passe dans le modele ResNet50 converti en TensorFlow Lite, puis enregistre le resultat
dans un journal CSV et dans la file d'envoi (hreth_envoi.py).

Decision (tete_terrain.py) : « terrain » par defaut (tete apprise sur des photos de champ),
« origine » = les 4 classes du modele (--decision ou [modele] decision de station.ini).

Statuts : sain | maladie | incertain | non_reconnu (pas une feuille de tomate connue, terrain)
          | pas_de_feuille (controle refuse).

Exemples :
  python3 hreth_detect.py --image feuille.jpg          # tester sur une image
  python3 hreth_detect.py                              # photo avec la camera
  python3 hreth_detect.py --recadrage 0.6              # garder le centre (60 %) de la photo
  python3 hreth_detect.py --position pos1 --envoyer    # puis envoyer au serveur (hreth_envoi.py)
  python3 hreth_detect.py --image x.jpg --sans-controle   # sauter le controle de feuille
  python3 hreth_detect.py --image x.jpg --sans-envoi      # essai : rien dans la file d'envoi
"""
import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime

import numpy as np
from PIL import Image

try:                                    # LiteRT (nouveau nom de TensorFlow Lite)
    from ai_edge_litert.interpreter import Interpreter
except ImportError:                     # ancienne version
    from tflite_runtime.interpreter import Interpreter

ICI = os.path.dirname(os.path.abspath(__file__))

# Controle de presence d'une feuille. Seuils fixes sur des images de test : a ajuster avec
# de vraies photos du Pi (les valeurs mesurees sont dans journal.csv).
SEUIL_EXG = 0.10          # indice de vert (2g - r - b) au-dela duquel un pixel est vegetal
PART_VEGETALE_MIN = 0.15  # au moins 15 % de l'image doit etre du vegetal
COHERENCE_MIN = 0.60      # le vegetal doit former des zones pleines, pas des points epars
LUMINOSITE_MIN, LUMINOSITE_MAX = 35, 235
NETTETE_MIN = 8.0         # variance du laplacien (image 256 px) : en dessous, photo floue
from tete_terrain import NOMS_ORIGINE as NOMS_FR  # noqa: E402  (les 4 classes du modele d'origine)


def _fichier_demande_camera():
    """captures/camera.demande : signale a l'agent du site (hreth_agent.py) que le cycle veut la
    camera ; l'agent la libere aussitot (le cycle passe en premier)."""
    try:
        import hreth_envoi
        dossier = hreth_envoi.lire_config()["stockage"]["dossier"]
    except Exception:
        dossier = os.path.join(ICI, "captures")
    os.makedirs(dossier, exist_ok=True)
    return os.path.join(dossier, "camera.demande")


def photographier(chemin, attente_camera_s=20):
    """Prend une photo avec la camera Raspberry Pi et l'enregistre en JPEG.
    Si l'agent du site utilise la camera, on la lui reprend (priorite au cycle)."""
    demande = _fichier_demande_camera()
    open(demande, "w").close()
    try:
        return _photographier(chemin, attente_camera_s)
    finally:
        try:
            os.remove(demande)
        except OSError:
            pass


def _photographier(chemin, attente_camera_s):
    try:
        from picamera2 import Picamera2
    except ImportError:
        import shutil
        import subprocess
        cmd = shutil.which("rpicam-still") or shutil.which("libcamera-still")
        if cmd is None:
            raise SystemExit("Ni Picamera2 ni rpicam-still : installer la caméra (voir rpicam-hello --list-cameras).")
        subprocess.run([cmd, "-n", "-t", "2000", "--autofocus-on-capture", "-o", chemin], check=True)
        return chemin
    fin = time.monotonic() + attente_camera_s
    while True:                         # l'agent libere la camera en moins d'une seconde
        try:
            cam = Picamera2()
            break
        except RuntimeError:
            if time.monotonic() > fin:
                raise
            time.sleep(0.5)
    cam.configure(cam.create_still_configuration())
    cam.start()
    time.sleep(2)                       # laisser l'exposition se regler
    try:
        cam.autofocus_cycle()           # camera 12 MP a mise au point automatique
    except Exception:
        pass
    cam.capture_file(chemin)
    cam.stop()
    cam.close()
    return chemin


def recadrer(chemin, recadrage=1.0):
    """Carre central de la photo (sans deformer la feuille)."""
    img = Image.open(chemin).convert("RGB")
    l, h = img.size
    cote = int(min(l, h) * recadrage)
    g, haut = (l - cote) // 2, (h - cote) // 2
    return img.crop((g, haut, g + cote, haut + cote))


def vers_tenseur(img, taille=224):
    """224 x 224, valeurs 0-255. Le modele contient deja preprocess_input de ResNet50 :
    on ne normalise pas ici."""
    return np.asarray(img.resize((taille, taille), Image.BILINEAR), dtype=np.float32)[None, ...]


def verifier_feuille(img):
    """Controle rapide (quelques ms, numpy seul) que l'image montre une feuille exploitable.

    Le modele ne sait pas dire « ce n'est pas une feuille » : sur une image sans feuille, il
    choisit quand meme une maladie, parfois avec 100 % de confiance. Ce controle ecarte
    les cas evidents : nuit, surexposition, sol nu, ciel, mur, flou, vegetal en points epars.
    Il ne distingue pas une feuille de tomate d'une autre plante.
    Renvoie (feuille_ok, raison, mesures).
    """
    p = np.asarray(img.resize((128, 128), Image.BILINEAR), dtype=np.float32)
    gris = p.mean(axis=2)
    exg = (2 * p[..., 1] - p[..., 0] - p[..., 2]) / (p.sum(axis=2) + 1e-6)   # vert, jaune > 0
    vegetal = (exg > SEUIL_EXG) & (gris > 25)
    centre = vegetal[1:-1, 1:-1]
    plein = centre & vegetal[:-2, 1:-1] & vegetal[2:, 1:-1] & vegetal[1:-1, :-2] & vegetal[1:-1, 2:]
    g2 = np.asarray(img.convert("L").resize((256, 256), Image.BILINEAR), dtype=np.float32)
    laplacien = g2[:-2, 1:-1] + g2[2:, 1:-1] + g2[1:-1, :-2] + g2[1:-1, 2:] - 4 * g2[1:-1, 1:-1]

    m = {"part_vegetale": round(float(vegetal.mean()), 3),
         "coherence": round(float(plein.sum() / max(int(centre.sum()), 1)), 3),
         "luminosite": round(float(gris.mean()), 1),
         "nettete": round(float(laplacien.var()), 1)}
    if m["luminosite"] < LUMINOSITE_MIN:
        return False, "image trop sombre", m
    if m["luminosite"] > LUMINOSITE_MAX:
        return False, "image surexposée", m
    if m["part_vegetale"] < PART_VEGETALE_MIN:
        return False, f"pas assez de végétal ({m['part_vegetale']:.0%})", m
    if m["coherence"] < COHERENCE_MIN:
        return False, "végétal épars, pas de feuille nette", m
    if m["nettete"] < NETTETE_MIN:
        return False, "image floue", m
    return True, "", m


def ecrire_journal(journal, resultat):
    """Ajoute une ligne au CSV. Si les colonnes ont change (ancienne version du script),
    l'ancien journal est renomme au lieu d'etre melange avec le nouveau."""
    colonnes = list(resultat)
    if os.path.exists(journal):
        with open(journal, newline="", encoding="utf-8") as f:
            entete = next(csv.reader(f), None)
        if entete != colonnes:
            os.rename(journal, journal.replace(".csv", datetime.now().strftime("_avant_%Y%m%d-%H%M%S.csv")))
    nouveau = not os.path.exists(journal)
    with open(journal, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=colonnes)
        if nouveau:
            w.writeheader()
        w.writerow(resultat)


def main():
    p = argparse.ArgumentParser(description="Détection des maladies de la tomate (HRETH-TECH)")
    p.add_argument("--modele", default=os.path.join(ICI, "tomato_resnet50_v1.tflite"))
    p.add_argument("--etiquettes", default=os.path.join(ICI, "labels.txt"))
    p.add_argument("--image", help="image à analyser ; sans cette option, on prend une photo")
    p.add_argument("--dossier", default=os.path.join(ICI, "captures"), help="photos et journal")
    p.add_argument("--seuil", type=float, default=0.70, help="décision d'origine : confiance minimale pour conclure")
    p.add_argument("--decision", choices=("terrain", "origine"),
                   help="terrain = tête apprise sur des photos de champ (défaut : [modele] de station.ini)")
    p.add_argument("--seuil-similarite", type=float,
                   help="terrain : ressemblance minimale avec une feuille connue (défaut 0,77)")
    p.add_argument("--recadrage", type=float, default=1.0, help="part du carré central gardée (0-1)")
    p.add_argument("--threads", type=int, default=4)
    p.add_argument("--position", help="position de la caméra (pos0, pos1, pos2)")
    p.add_argument("--envoyer", action="store_true", help="envoyer la file au serveur juste après")
    p.add_argument("--sans-controle", action="store_true", help="ne pas vérifier la présence d'une feuille")
    p.add_argument("--sans-envoi", action="store_true", help="essai : ne rien mettre dans la file d'envoi")
    a = p.parse_args()

    os.makedirs(a.dossier, exist_ok=True)
    horodatage = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    chemin = a.image or photographier(os.path.join(a.dossier, f"{horodatage}.jpg"))

    img = recadrer(chemin, a.recadrage)
    if a.sans_controle:
        feuille_ok, raison, mesures = True, "", {}
    else:
        feuille_ok, raison, mesures = verifier_feuille(img)

    # Toujours les memes colonnes, pour que le journal CSV reste lisible
    resultat = {"horodatage": horodatage, "image": os.path.basename(chemin), "classe": None,
                "nom": None, "confiance": None, "statut": "pas_de_feuille", "raison": raison,
                "duree_ms": None, "decision": None, "similarite": None, "p_maladie": None}
    resultat.update({k: mesures.get(k) for k in ("part_vegetale", "coherence", "luminosite", "nettete")})
    version = os.path.splitext(os.path.basename(a.modele))[0]

    if feuille_ok:                      # le modele n'est charge que s'il y a une feuille
        import tete_terrain
        try:
            import hreth_envoi
            reglage = hreth_envoi.lire_config()["modele"]
        except Exception:
            reglage = {}
        seuil_sim = a.seuil_similarite
        if seuil_sim is None and reglage.get("seuil_similarite", "").strip():
            seuil_sim = float(reglage["seuil_similarite"])
        decideur = tete_terrain.Decideur(a.modele, a.etiquettes, threads=a.threads, seuil_origine=a.seuil,
                                         decision=a.decision or reglage.get("decision", "terrain").strip().lower(),
                                         seuil_similarite=seuil_sim)
        version = decideur.version
        t0 = time.perf_counter()
        d = decideur.analyser(vers_tenseur(img))
        resultat.update({k: d.get(k) for k in ("classe", "nom", "confiance", "statut", "raison",
                                               "decision", "similarite", "p_maladie")})
        resultat["duree_ms"] = round(1000 * (time.perf_counter() - t0))

    ecrire_journal(os.path.join(a.dossier, "journal.csv"), resultat)
    print(json.dumps(resultat, ensure_ascii=False))

    # File d'attente d'envoi (hreth_envoi.py) : une panne ici ne doit jamais casser la détection
    if a.sans_envoi:
        return
    try:
        import hreth_envoi
        hreth_envoi.ajouter(resultat, chemin, position=a.position, version_modele=version)
        if a.envoyer:
            print(json.dumps({"envoi": hreth_envoi.envoyer()}, ensure_ascii=False))
    except Exception as e:
        print(f"[envoi] {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
