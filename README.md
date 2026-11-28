# HRETH-TECH — logiciel de la station (Raspberry Pi)

Station solaire qui photographie des plants de tomate, vérifie qu'il y a bien une feuille,
détecte la maladie sur place (ResNet50 en TFLite / LiteRT) et envoie le résultat au serveur
quand le réseau le permet.

| Fichier | Rôle |
|---|---|
| `hreth_detect.py` | photo → contrôle de feuille → diagnostic → `captures/journal.csv` + file d'envoi |
| `hreth_parcelle.py` | relevé quotidien de la parcelle vue d'en haut (~1 m) : grille de cases, mesures, modèle, score de risque, carte de chaleur |
| `hreth_envoi.py` | file d'attente SQLite (`captures/file_envoi.db`) et envoi au serveur (captures et relevés) |
| `tomato_resnet50_v1.tflite`, `labels.txt` | le modèle et l'ordre de ses 4 classes |
| `station.exemple.ini` | modèle de configuration, à copier en `station.ini` |
| `installer_venv.sh` | crée l'environnement Python `.venv` sur le Pi |

Pas dans Git (voir `.gitignore`) : `station.ini` (secret), `captures/` (données), `.venv/`.

## Mettre à jour la station

Dans le terminal du Pi (Raspberry Pi Connect, SSH ou écran) :

```bash
cd ~/hreth && git pull
```

Si `requirements.txt` a changé : `bash installer_venv.sh`.

## Utilisation

```bash
.venv/bin/python hreth_detect.py --position pos1 --envoyer   # photo + diagnostic + envoi
.venv/bin/python hreth_detect.py --image feuille.jpg         # tester sur une image
.venv/bin/python hreth_parcelle.py --envoyer                 # relevé de la parcelle + envoi
.venv/bin/python hreth_parcelle.py --image parcelle.jpg      # relevé sur une image
.venv/bin/python hreth_envoi.py etat                         # file d'attente
.venv/bin/python hreth_envoi.py envoyer                      # renvoyer ce qui reste
```

Le format d'envoi vers le serveur est décrit dans `API_ENVOI.md`, dans le dépôt du serveur (`hreth-serveur`).
