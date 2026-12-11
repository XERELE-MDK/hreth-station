#!/usr/bin/env bash
# HRETH-TECH - cree (ou verifie) l'environnement Python de la station, sur le Raspberry Pi.
#
#   cd ~/hreth && bash installer_venv.sh
#
# Un environnement virtuel ne se copie pas du PC vers le Pi (processeur different) :
# il se cree sur le Pi lui-meme. Le script peut etre relance sans risque.
set -euo pipefail
cd "$(dirname "$0")"

echo "== 1/4 Paquets systeme (camera, numpy et Pillow compiles pour le Pi)"
# Picamera2 n'existe que via apt. numpy et Pillow viennent aussi d'apt : ce sont ceux
# avec lesquels Picamera2 a ete compilee (un numpy de pip trop recent peut la casser).
manquants=()
for p in python3-venv python3-picamera2 python3-numpy python3-pil python3-gpiozero; do
    dpkg -s "$p" >/dev/null 2>&1 || manquants+=("$p")
done
if ((${#manquants[@]})); then
    sudo apt update && sudo apt install -y "${manquants[@]}"
else
    echo "   deja installes"
fi

echo "== 2/4 Environnement virtuel .venv (voit les paquets systeme)"
if [[ -x .venv/bin/python ]]; then
    echo "   .venv existe deja : on le garde"
else
    python3 -m venv --system-site-packages .venv
fi

echo "== 3/4 LiteRT (moteur du modele)"
# pip ne remplace pas numpy / Pillow d'apt s'ils conviennent deja.
if ! .venv/bin/pip install -r requirements.txt; then
    echo "   ai-edge-litert indisponible pour ce Python, essai de tflite-runtime"
    .venv/bin/pip install tflite-runtime
fi

echo "   OpenCV (assemblage des photos de la sequence d'analyse)"
# --no-deps : surtout ne pas remplacer le numpy d'apt (Picamera2 a ete compilee avec lui).
.venv/bin/pip install --no-deps opencv-python-headless \
    || echo "   OpenCV indisponible : la sequence fera une simple mosaique (sans assemblage)"

echo "== 4/4 Verification"
.venv/bin/python - <<'EOF'
import importlib, sys
print("   Python", sys.version.split()[0])
ok = True
for nom, module in (("LiteRT", "ai_edge_litert.interpreter"), ("tflite-runtime", "tflite_runtime.interpreter")):
    try:
        importlib.import_module(module); print(f"   {nom} : OK"); break
    except ImportError:
        pass
else:
    print("   ERREUR : ni LiteRT ni tflite-runtime"); ok = False
for nom in ("numpy", "PIL", "picamera2", "serial", "gpiozero"):
    try:
        m = importlib.import_module(nom); print(f"   {nom} {getattr(m, '__version__', '')} : OK")
    except Exception as e:                 # ex. numpy de pip incompatible avec Picamera2
        print(f"   ERREUR {nom} : {e}"); ok = False
try:                                       # facultatif : sans lui, mosaique au lieu d'assemblage
    import cv2; print(f"   OpenCV {cv2.__version__} : OK")
except Exception as e:
    print(f"   (OpenCV absent : {e})")
sys.exit(0 if ok else 1)
EOF
echo "Pret. Essai : .venv/bin/python hreth_detect.py --image <photo.jpg>"
