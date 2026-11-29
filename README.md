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
| `materiel/` | `esp32.py` (serial link, 24 h climate), `gsm.py` (SIM800L SMS), `buzzer.py`, `horloge.py` |
| `firmware/hreth_esp32/` | ESP32 firmware (see `firmware/README.md`) |
| `systemd/hreth-cycle.service` | runs the cycle every time the Pi boots |
| `tests/` | 12 tests without hardware (ESP32 and SIM800L simulated): `.venv/bin/pytest -q tests` |
| `tomato_resnet50_v1.tflite`, `labels.txt` | the model and the order of its 4 classes |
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
   dtoverlay=uart3
   ```
   and disable the serial console (`sudo raspi-config` → *Interface Options* → *Serial Port*:
   console **no**, serial port **yes**). Check the name of the ESP32 port with `ls -l /dev/ttyAMA*`
   and put it in `[esp32] port` if it is not `/dev/ttyAMA3`.
2. **Wiring** ESP32 ↔ Pi: GPIO17 (ESP32 TX) → Pi GPIO5; GPIO16 (ESP32 RX) ← Pi GPIO4;
   GPIO27 (ESP32) ← Pi GPIO17 ("done" line); **common ground**. See the architecture document.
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
