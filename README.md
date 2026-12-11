# HRETH-TECH — station software (Raspberry Pi + ESP32)

A solar-powered station that photographs a tomato plot from above (~1 m), builds a risk map
(leaf check, non-AI measurements, a ResNet50 model running on LiteRT, 24-hour climate), sends the
result to the server whenever a network is available, and alerts the farmer by SMS.

- **ESP32**: hardware controller, always powered. It sleeps, measures the climate every 15 min,
  powers the Pi on every day at 10:00, drives the servos, and powers the Pi off at the end.
- **Raspberry Pi**: the brain, powered on a few minutes a day. Photo, analysis, upload, SMS.

| File | Role |
|---|---|
| `hreth_cycle.py` | **the full cycle**, started by systemd at boot: time → climate (ESP32) → servos → surveys → upload → buzzer + SMS if red → "done" → shutdown |
| `hreth_parcelle.py` | plot survey: grid of cells, measurements, model, risk score, heat map |
| `hreth_detect.py` | diagnosis of a single leaf + leaf check |
| `hreth_envoi.py` | SQLite upload queue (`captures/file_envoi.db`) and upload to the server; reads `station.ini` |
| `hreth_balayage.py` | **analysis sequence**: the camera sweeps a grid of positions (servos), the photos are stitched (OpenCV, else a plain mosaic) and analysed as one plot; used by the agent |
| `hreth_agent.py` | **live control agent** for the website: MJPEG video, real-time leaf analysis, photo + survey, uploaded-image analysis, camera orientation (servos through the ESP32), fixed list of actions; HMAC-signed requests + address filter; standard library only |
| `materiel/` | `esp32.py` (serial link, 24 h climate), `climat.py` (DHT22 on the Pi GPIO), `gsm.py` (SIM800L SMS), `buzzer.py`, `horloge.py` |
| `firmware/hreth_esp32/` | ESP32 firmware (see `firmware/README.md`) |
| `systemd/hreth-cycle.service` | runs the cycle every time the Pi boots |
| `systemd/hreth-agent.service` | keeps the live control agent running |
| `tests/` | 67 tests without hardware (ESP32, SIM800L, camera and DHT22 simulated): `.venv/bin/pytest -q tests` |
| `tomato_resnet50_v1.tflite`, `labels.txt` | the model and the order of its 4 classes |
| `tete_terrain.py`, `tete_terrain.npz` | **field decision** (default): the model extracts features, a head learned on field photos decides (see below) |
| `outils/tete_terrain/` | rebuild `tete_terrain.npz` on a PC (`features.py`, then `build_head.py`) |
| `station.exemple.ini` | configuration template, to copy to `station.ini` |
| `installer_venv.sh` | creates the `.venv` Python environment on the Pi |

Not in Git (see `.gitignore`): `station.ini` (secret), `captures/` (data), `.venv/`.

## Updating the station

```bash
cd ~/hreth && git pull
bash installer_venv.sh          # if requirements.txt changed (here: + pyserial, gpiozero)
```

Compare `station.exemple.ini` with your `station.ini`: new `[esp32]`, `[cycle]` and `[sms]` sections
exist (default values apply when they are missing).

## Enabling the automatic cycle (once)

1. **Serial ports** in `/boot/firmware/config.txt`, then reboot:
   ```text
   enable_uart=1
   dtoverlay=disable-bt
   dtoverlay=uart5
   ```
   and disable the serial console (`sudo raspi-config` → *Interface Options* → *Serial Port*:
   console **no**, serial port **yes**), or without the menu:
   ```bash
   sudo raspi-config nonint do_serial_cons 1 && sudo raspi-config nonint do_serial_hw 0
   ```
   `disable-bt` puts the full PL011 UART (stable baud rate) on GPIO14/15 for the ESP32
   (`/dev/serial0`) and turns Bluetooth off; `uart5` is for the SIM800L (`/dev/ttyAMA5`).
   After the reboot, `ls -l /dev/serial0 /dev/ttyAMA*` must show `serial0 -> ttyAMA0` and `ttyAMA5`,
   and `/boot/firmware/cmdline.txt` must no longer contain `console=serial0`.
   Optional: `gpio=17=ip,pd` keeps the "done" line low while the ESP32 is unplugged.
   These commands are typed **on the Pi** (`ssh hr@<pi address>`), not on the PC.
2. **Wiring**: see [Wiring](#wiring) below (ESP32 ↔ Pi link, servos, DHT22, SIM800L).
3. **Password-less shutdown** for the `hr` user (the cycle powers the Pi off):
   ```bash
   echo 'hr ALL=(root) NOPASSWD: /usr/sbin/shutdown' | sudo tee /etc/sudoers.d/hreth-shutdown
   sudo chmod 440 /etc/sudoers.d/hreth-shutdown
   ```
4. **Service**:
   ```bash
   sudo cp systemd/hreth-cycle.service /etc/systemd/system/
   sudo systemctl daemon-reload && sudo systemctl enable hreth-cycle.service
   ```
5. While tuning, keep `eteindre = non` in `[cycle]`; switch to `oui` in the field.

## Wiring

Tested on the bench on 2026-12-11: Pi ↔ ESP32 link, both servos driven from the website, DHT22 read by
the website. ESP32 pins are given by the label printed on the board (D18, RX2…): their physical
position depends on the board version (30 or 38 pins).

**ESP32 ↔ Raspberry Pi (UART0, 115200 baud)**

| Raspberry Pi | ESP32 | Role |
|---|---|---|
| pin 8, GPIO14 (TXD) | RX2 (GPIO16) | orders from the Pi |
| pin 10, GPIO15 (RXD) | TX2 (GPIO17) | ESP32 replies |
| pin 11, GPIO17 | D27 (GPIO27) | "done" line; a short pulse (< 0.5 s) wakes the ESP32 |
| pin 39 (or 6, 9, 14, 20, 25…), GND | GND | **common ground: mandatory** |

Do not use RX0/TX0 (GPIO3/1) on the ESP32: they are the USB serial port.

**Servos on the ESP32**

| Servo | Signal (orange) | + (red) | − (brown) |
|---|---|---|---|
| pan (bottom, rotation) | D18 | **VIN** | GND |
| tilt (top, tilt) | D19 | **VIN** | GND |

- VIN is the USB 5 V: enough for a bench test. In the field, use a separate 5 V supply (12 V → 5 V
  converter, ≥ 2 A) with its ground joined to the ESP32's, plus a 470–1000 µF capacitor across the servo supply.
- Never power a servo from the 3V3 pin (weak torque, ESP32 brownout resets) or from a GPIO pin
  (3.3 V, 20–40 mA). Avoid D12: it is a boot strapping pin.

**DHT22 on the Raspberry Pi**

| DHT22 | Raspberry Pi |
|---|---|
| + (VCC) | pin 1 (3.3 V) |
| out (DATA) | pin 7 (GPIO4) |
| − (GND) | pin 6 |

**Other parts on the Pi**: SIM800L RX ← pin 32 (GPIO12, TXD5), SIM800L TX → pin 33 (GPIO13, RXD5),
common ground; buzzer through a 2N2222 transistor on pin 15 (GPIO22); DS3231 clock on pins 3/5 (I2C),
VCC on pin 17. Relay IN on ESP32 D26.

## Climate sensor (DHT22) on the Pi

| DHT22 | Raspberry Pi |
|---|---|
| VCC | **pin 1 (3.3 V)** — never pin 2/4 (5 V): the GPIO pins only accept 3.3 V |
| GND | pin 6 |
| DATA | pin 7 (GPIO4), with a 10 kΩ resistor between DATA and 3.3 V (often already on modules) |

Add `dtoverlay=dht11,gpiopin=4` to `/boot/firmware/config.txt` (the kernel driver also handles the
DHT22), reboot, and keep `[climat] source = gpio`. The serial link to the ESP32 uses **UART0**
(GPIO14 pin 8 TX, GPIO15 pin 10 RX) and the SIM800L **UART5** (GPIO12 pin 32 TX, GPIO13 pin 33 RX).

## Live control from the website

1. On the server: `manage.py configurer_agent HRETH-01 --url http://<pi address>:8765` (prints the secret once).
2. In `station.ini`, section `[agent]`: `actif = oui`, the `secret`, and `autorises` = the server's address.
3. `sudo cp systemd/hreth-agent.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now hreth-agent.service`
4. On the site, team accounts get an « En direct » button on each station page.
5. Camera orientation: the « Orienter la caméra » panel sends `GET/POST /servo` (`{"pan": 90, "tilt": 60}`
   or `{"position": "pos1"}`); the agent clamps to `[servos]` in `station.ini` (same limits as the
   firmware) and allows one movement at a time. Set `inverser_pan` / `inverser_tilt = oui` if an arrow
   turns the wrong way.
6. While the website talks to the agent (5 min window), the agent sends `{"cmd":"maintenance"}` to the
   ESP32 every minute: the ESP32 keeps the Pi powered and listens (firmware 1.1, 2 h at most). If the
   ESP32 sleeps, the agent wakes it with a short pulse on the "done" line and retries once. The
   automatic cycle and the agent never use the serial port at the same time (file lock): the site then
   shows « cycle automatique en cours ».

The agent opens the camera only while someone watches and releases it after 30 s; the automatic
cycle always has priority (`captures/camera.demande`). The website reopens the video every 100 s (the
agent ends each stream after 120 s) and retries 3 times after a cut; the agent never resends a frozen
frame: a frame older than 4 s, or a dead capture thread, restarts the camera.

## Disease decision: field head (v2)

The original model (4 classes, trained on lab photos from Kaggle `zunorain/tomato-dataset-v2`) answers
« alternariose » on almost anything taken in the field: 99 % on a plain grey image, 100 % on a photo of a
room (measured on the station, 2026-12-11). The **field head** keeps the model to extract 2,048 features
(`global_average_pooling` layer) and decides on its own:

1. **Similarity** with 744 field photos of tomato leaves (PlantDoc): below 0.77 → `non_reconnu`.
2. **Healthy / diseased** (logistic regression): under 40 % `sain`, from 60 % `maladie`, in between `incertain`.
3. **Disease name** (second regression, 7 diseases: alternariose, cladosporiose, mildiou, mosaïque, septoriose,
   tache bactérienne, TYLCV), shown only from 50 % confidence; otherwise `maladie_a_confirmer`.

The leaf check (night, blur, bare soil…) still runs first. It is used everywhere: live leaf analysis, plot
surveys (each cell; a cell `non_reconnu` stays « feuillage » and only colour, trend and climate score it),
the analysis sequence and `hreth_detect.py`. Same speed (~235 ms per cell on the Pi 4). `version_modele`
becomes `tomato_resnet50_v1+tete_terrain`; the server accepts the new `non_reconnu` status.

Settings (`[modele]` in `station.ini`): `decision = terrain` (default) or `origine` (former behaviour);
`seuil_similarite` (empty = 0.77; lower it, e.g. 0.72, if real leaves come out « non reconnue »). The station
falls back to `origine` by itself if the head file is missing or LiteRT cannot read internal layers.

Performance reported by the head's author (5-fold cross-validation on 744 PlantDoc field photos, 63 healthy):
healthy recognised 81 % (original model 10 %), diseased 94 % (96 %), firm answer 87 %, disease name right 86 %
when shown, 238 of 239 non-plant images rejected. **These figures do not come from our plants** and the
cross-validation script is not in the repository: check on 20–30 photos of our tomatoes with an agronomist,
then retrain with our own photos and an « other » class.

Rebuild the head on a PC:
```bash
pip install ai-edge-litert numpy opencv-python scikit-learn
git clone --depth 1 https://github.com/pratikkayal/PlantDoc-Dataset
python3 outils/tete_terrain/features.py PlantDoc-Dataset tomato_resnet50_v1.tflite   # feats.npz
python3 outils/tete_terrain/build_head.py                                            # tete_terrain.npz
```

Data: PlantDoc — D. Singh, N. Jain, P. Jain, P. Kayal, S. Kumawat, N. Batra, *PlantDoc: A Dataset for Visual
Plant Disease Detection*, CoDS-COMAD 2020, CC BY 4.0 (<https://github.com/pratikkayal/PlantDoc-Dataset>).
`tete_terrain.npz` is derived from it (it contains the features of the reference photos).

Manual test without filling the upload queue: `.venv/bin/python hreth_detect.py --image x.jpg --sans-envoi`.

## Analysis sequence

The « Séquence d'analyse » button of the live page (`POST /balayage`, then `GET /balayage` for the
progress) starts from the start position, takes a photo at each point of a grid of `colonnes` × `lignes`
positions spaced by `pas_pan` / `pas_tilt` degrees (serpentine order, `attente_s` to let the camera settle),
returns to the start position, stitches the photos into one image and runs the usual plot analysis on it
(grid of cells, model on 200 cells at most, risk score, heat map). Defaults come from `[balayage]` in
`station.ini`; the website can change them for one run (up to 5 × 4 photos). One sequence at a time; the
result keeps the stitched image, the risk map and the summary, and can be saved as a survey (`envoyer`).

- Photos are halved (1640 px wide) before stitching, and the cells are 112 px: the same ~8 cm on the
  ground as the 224 px cells of a full-resolution survey.
- Stitching needs overlap and texture: with the IMX219 standard lens (~62° × 49°), a 20° step leaves about
  60 % overlap. If OpenCV is missing or finds no common points, the photos are put side by side (« mosaïque »).
- OpenCV: `installer_venv.sh` installs `opencv-python-headless` with `--no-deps` so that pip never replaces
  apt's numpy (Picamera2 is built against it).
- First bench run (2026-12-11): 3 × 2 photos, 18 s from start to result.

## Troubleshooting

| Symptom | Cause found | Fix |
|---|---|---|
| `pas de réponse de l'ESP32`, or `commande inconnue ou incomplete` for valid commands | no common ground between the Pi and the ESP32 (the Pi's orders arrive garbled) | GND wire between a Pi GND pin and the ESP32 GND |
| The ESP32 goes back to sleep after ~25 s | "done" line (Pi GPIO17) floating high | common ground; optionally `gpio=17=ip,pd` in `config.txt` |
| `/dev/serial0` missing | UART not enabled | the three `config.txt` lines, then reboot |
| ESP32 replies garbled or random characters | serial console still on GPIO14/15, or mini UART | disable the console; keep `dtoverlay=disable-bt` |
| DHT22: `Connection timed out`, kernel log `Only 0 signal edges detected` | sensor dead or not powered (the first one died during rewiring) | check + on pin 1, − on a GND pin, out on pin 7; replace the sensor |
| DHT22: occasional `Input/output error` | read more often than every 2 s | normal; the agent spaces its reads and retries |
| Sequence photos almost identical along pan | pan servo too weak (powered from 3V3) to turn the camera | pan servo + on VIN or a separate 5 V supply |
| Blurred sequence photos | camera still swinging, long exposure in a dark room | increase `[balayage] attente_s`; more light |
| Live video freezes | stream ended after 120 s or camera stalled | fixed: the site reopens the stream, the agent restarts a stalled camera |
| ESP32 resets when a servo moves (`Brownout`) | servo powered from 3V3 or a weak USB port | servos on VIN or a separate 5 V supply, plus a capacitor |

Quick test from the Pi:
```bash
cd ~/hreth && .venv/bin/python -c "from materiel.esp32 import ESP32; e=ESP32('/dev/serial0',115200); print(e.bonjour()); print(e.servo(90,80)); e.fermer()"
```

## Manual use

```bash
.venv/bin/python hreth_cycle.py --ne-pas-eteindre                 # one full cycle, Pi left on
.venv/bin/python hreth_cycle.py --image test.jpg --sans-esp32 --sans-sms --ne-pas-eteindre
.venv/bin/python hreth_parcelle.py --envoyer                       # a single survey + upload
.venv/bin/python hreth_envoi.py etat                               # upload queue
journalctl -u hreth-cycle -n 50                                    # the last automatic cycle
```

Each cycle writes a summary line to `captures/cycles.jsonl` (surveys, climate, upload, SMS, errors)
and details to `captures/hreth.log`. The climate received from the ESP32 accumulates in
`captures/meteo.csv`.

The upload format is described in `API_ENVOI.md`, in the server repository (`hreth-serveur`).
Surveys also carry, in `meteo`, `heures_humides_24h`, `t_min_24h`, `t_max_24h` and `mesures_24h`:
the current servers accept them (ignored fields) until they store them.
