# ESP32 firmware (`hreth_esp32/`)

The ESP32 is the station's hardware controller: it sleeps, measures the climate every 15 min
(DHT22), powers the Pi on once a day at 10:00 through the relay, drives the servos on the Pi's
orders, then powers the Pi off 25 s after "done" (or after 8 min if the Pi stops responding).

## Uploading (from the PC, USB cable)

**Arduino IDE**: open `hreth_esp32/hreth_esp32.ino`, board **ESP32 Dev Module**, libraries
**DHT sensor library** (Adafruit) and **ESP32Servo**, then "Upload".

**Command line** (`arduino-cli` ships with Arduino IDE):

```bash
CLI=/opt/arduino-ide/resources/app/lib/backend/resources/arduino-cli
$CLI compile --fqbn esp32:esp32:esp32 firmware/hreth_esp32
$CLI upload  --fqbn esp32:esp32:esp32 -p /dev/ttyUSB0 firmware/hreth_esp32
```

Verified: compiles with the esp32 core 3.3.12 (firmware 1.1: 24 % of program memory).

## Debug messages

USB serial monitor at 115200 baud: `# mesure 27.4 C 81.0 %`, `# cycle : allumage du Pi`,
`# sommeil 900 s`…

## Before uploading: check the top of the file

| Setting | Default |
|---|---|
| `RELAIS_ACTIF_HAUT` | `true` (set `false` if the relay module is active-low) |
| Pins | servos GPIO18 (pan) / GPIO19 (tilt), relay GPIO26, "done" GPIO27 (← Pi GPIO17), serial link GPIO16 (RX ← Pi GPIO14) / GPIO17 (TX → Pi GPIO15), optional DHT22 GPIO4 (the project's sensor is on the Pi) |
| `HEURE_CYCLE`, `MINUTE_CYCLE` | 10:00 (Mauritania time = UTC) |
| `PAN_MIN/MAX`, `TILT_MIN/MAX` | servo limits: set them so an axis is never forced |

## Behaviour at power-up

Connecting the battery (or a reset) starts **a cycle immediately**: handy to check the station
on site. The ESP32 then receives the exact time from the Pi and runs at 10:00 every day.

## Live control from the website (firmware 1.1)

- The Pi's agent sends `{"cmd":"maintenance"}` every minute while someone uses the website
  (5 min window). Each one, and each `servo` command, pushes the Pi power-off back by 5 min,
  capped at 2 h from the start of the cycle (battery).
- `bonjour` now also returns the servo position (`pan`, `tilt`) and the remaining time (`reste_s`).
- The "done" wire (Pi GPIO17 → ESP32 GPIO27) also **wakes** a sleeping ESP32: a short pulse
  (< 0.5 s) wakes it and opens a listening window; only a level held ≥ 0.5 s means "done".
  If the ESP32 does not answer a servo order, the agent sends this pulse and retries once.
- `DHT_SUR_ESP32 = false`: the DHT22 is on the Pi (GPIO4); set `true` only if one is wired to the ESP32.

Flashed and tested on 2026-12-11: `bonjour`, `maintenance` and `servo` answered from the Pi over UART0,
both servos moved from the website (Django → Pi agent → ESP32).

| Board label | GPIO | Wired to |
|---|---|---|
| RX2 | 16 | Pi pin 8 (GPIO14, TXD) |
| TX2 | 17 | Pi pin 10 (GPIO15, RXD) |
| D27 | 27 | Pi pin 11 (GPIO17), "done" / wake-up line |
| GND | — | a Pi GND pin (e.g. pin 39): **mandatory common ground** |
| D18 | 18 | pan servo signal (orange) |
| D19 | 19 | tilt servo signal (orange) |
| VIN | — | servo + (red) for a bench test; separate 5 V supply in the field |
| D26 | 26 | relay IN |

Upload without opening the IDE (port free, Arduino serial monitor closed):

```bash
CLI=/opt/arduino-ide/resources/app/lib/backend/resources/arduino-cli
$CLI compile --fqbn esp32:esp32:esp32 firmware/hreth_esp32 && \
$CLI upload --fqbn esp32:esp32:esp32 -p /dev/ttyUSB0 firmware/hreth_esp32
```

## Servo test sketch (`test_servos/`)

Stand-alone test, without the Pi: pan on D18, tilt on D19 (`TILT_BRANCHE`), serial monitor at
115200 with "Newline": `p90`, `t60`, `c` (centre), `s` (sweep on/off). Servo red wires on VIN
(USB 5 V) for a bench test, a separate 5 V supply in the field; never on a GPIO pin.
