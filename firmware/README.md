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

Verified: compiles with the esp32 core 3.3.12 (24 % of program memory).

## Debug messages

USB serial monitor at 115200 baud: `# mesure 27.4 C 81.0 %`, `# cycle : allumage du Pi`,
`# sommeil 900 s`…

## Before uploading: check the top of the file

| Setting | Default |
|---|---|
| `RELAIS_ACTIF_HAUT` | `true` (set `false` if the relay module is active-low) |
| Pins | DHT22 GPIO4, servos GPIO18 / GPIO19, relay GPIO26, "done" GPIO27, serial link GPIO16 (RX) / GPIO17 (TX) |
| `HEURE_CYCLE`, `MINUTE_CYCLE` | 10:00 (Mauritania time = UTC) |
| `PAN_MIN/MAX`, `TILT_MIN/MAX` | servo limits: set them so an axis is never forced |

## Behaviour at power-up

Connecting the battery (or a reset) starts **a cycle immediately**: handy to check the station
on site. The ESP32 then receives the exact time from the Pi and runs at 10:00 every day.
