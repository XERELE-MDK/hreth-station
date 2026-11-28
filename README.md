# HRETH-TECH — logiciel de la station (Raspberry Pi + ESP32)

Station solaire qui photographie une parcelle de tomates vue d'en haut (~1 m), calcule une carte
de risque (contrôle de feuille, mesures sans IA, modèle ResNet50 en LiteRT, climat des 24 h),
envoie le résultat au serveur quand le réseau le permet et prévient l'agriculteur par SMS.

- **ESP32** : contrôleur matériel, toujours alimenté. Dort, mesure le climat toutes les 15 min,
  allume le Pi chaque jour à 10:00, pilote les servos, coupe le Pi à la fin.
- **Raspberry Pi** : le cerveau, allumé quelques minutes par jour. Photo, analyse, envoi, SMS.

| Fichier | Rôle |
|---|---|
| `hreth_cycle.py` | **le cycle complet**, lancé par systemd au démarrage : heure → climat (ESP32) → servos → relevés → envoi → buzzer + SMS si rouge → « terminé » → arrêt |
| `hreth_parcelle.py` | relevé de la parcelle : grille de cases, mesures, modèle, score de risque, carte de chaleur |
| `hreth_detect.py` | diagnostic d'une feuille isolée + contrôle de feuille |
| `hreth_envoi.py` | file d'attente SQLite (`captures/file_envoi.db`) et envoi au serveur ; réglages de `station.ini` |
| `materiel/` | `esp32.py` (liaison série, climat 24 h), `gsm.py` (SMS SIM800L), `buzzer.py`, `horloge.py` |
| `firmware/hreth_esp32/` | programme de l'ESP32 (voir `firmware/README.md`) |
| `systemd/hreth-cycle.service` | lance le cycle à chaque démarrage du Pi |
| `tests/` | 12 tests sans matériel (ESP32 et SIM800L simulés) : `.venv/bin/pytest -q tests` |
| `tomato_resnet50_v1.tflite`, `labels.txt` | le modèle et l'ordre de ses 4 classes |
| `station.exemple.ini` | modèle de configuration, à copier en `station.ini` |
| `installer_venv.sh` | crée l'environnement Python `.venv` sur le Pi |

Pas dans Git (voir `.gitignore`) : `station.ini` (secret), `captures/` (données), `.venv/`.

## Mettre à jour la station

```bash
cd ~/hreth && git pull
bash installer_venv.sh          # si requirements.txt a changé (ici : + pyserial, gpiozero)
```

Comparer `station.exemple.ini` avec votre `station.ini` : de nouvelles sections `[esp32]`, `[cycle]`
et `[sms]` existent (les valeurs par défaut s'appliquent si elles manquent).

## Mise en service du cycle automatique (une fois)

1. **Liaisons série** dans `/boot/firmware/config.txt`, puis redémarrer :
   ```text
   enable_uart=1
   dtoverlay=uart3
   ```
   et désactiver la console série (`sudo raspi-config` → *Interface Options* → *Serial Port* :
   console **non**, port série **oui**). Vérifier le nom du port de l'ESP32 : `ls -l /dev/ttyAMA*`,
   et le reporter dans `[esp32] port` si ce n'est pas `/dev/ttyAMA3`.
2. **Câblage** ESP32 ↔ Pi : GPIO17 (ESP32 TX) → GPIO5 du Pi ; GPIO16 (ESP32 RX) ← GPIO4 du Pi ;
   GPIO27 (ESP32) ← GPIO17 du Pi (« terminé ») ; **masse commune**. Voir le document d'architecture.
3. **Arrêt sans mot de passe** pour l'utilisateur `hr` (le cycle éteint le Pi) :
   ```bash
   echo 'hr ALL=(root) NOPASSWD: /usr/sbin/shutdown' | sudo tee /etc/sudoers.d/hreth-shutdown
   sudo chmod 440 /etc/sudoers.d/hreth-shutdown
   ```
4. **Service** :
   ```bash
   sudo cp systemd/hreth-cycle.service /etc/systemd/system/
   sudo systemctl daemon-reload && sudo systemctl enable hreth-cycle.service
   ```
5. Pendant la mise au point, garder `eteindre = non` dans `[cycle]` ; passer à `oui` sur le terrain.

## Utilisation à la main

```bash
.venv/bin/python hreth_cycle.py --ne-pas-eteindre                 # un cycle complet, Pi laissé allumé
.venv/bin/python hreth_cycle.py --image essai.jpg --sans-esp32 --sans-sms --ne-pas-eteindre
.venv/bin/python hreth_parcelle.py --envoyer                       # un relevé seul + envoi
.venv/bin/python hreth_envoi.py etat                               # file d'attente
journalctl -u hreth-cycle -n 50                                    # le dernier cycle automatique
```

Chaque cycle laisse une ligne de bilan dans `captures/cycles.jsonl` (relevés, climat, envoi, SMS,
erreurs) et le détail dans `captures/hreth.log`. Le climat reçu de l'ESP32 s'accumule dans
`captures/meteo.csv`.

Le format d'envoi vers le serveur est décrit dans `API_ENVOI.md`, dans le dépôt du serveur
(`hreth-serveur`). Le relevé contient en plus, dans `meteo`, `heures_humides_24h`, `t_min_24h`,
`t_max_24h` et `mesures_24h` : les serveurs actuels les acceptent (champs ignorés) en attendant
de les enregistrer.
