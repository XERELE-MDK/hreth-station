# Programme de l'ESP32 (`hreth_esp32/`)

L'ESP32 est le contrôleur matériel de la station : il dort, mesure le climat toutes les 15 min
(DHT22), allume le Pi une fois par jour à 10:00 par le relais, pilote les servos sur ordre du Pi,
puis coupe le Pi 25 s après « terminé » (ou au bout de 8 min si le Pi ne répond plus).

## Téléverser (depuis le PC, câble USB)

**Arduino IDE** : ouvrir `hreth_esp32/hreth_esp32.ino`, carte **ESP32 Dev Module**, bibliothèques
**DHT sensor library** (Adafruit) et **ESP32Servo**, puis « Téléverser ».

**En ligne de commande** (l'`arduino-cli` est fourni avec Arduino IDE) :

```bash
CLI=/opt/arduino-ide/resources/app/lib/backend/resources/arduino-cli
$CLI compile --fqbn esp32:esp32:esp32 firmware/hreth_esp32
$CLI upload  --fqbn esp32:esp32:esp32 -p /dev/ttyUSB0 firmware/hreth_esp32
```

Vérifié : compile avec le cœur esp32 3.3.12 (24 % de la mémoire programme).

## Messages de débogage

Moniteur série USB à 115200 bauds : `# mesure 27.4 C 81.0 %`, `# cycle : allumage du Pi`,
`# sommeil 900 s`…

## Avant de téléverser : à vérifier dans le haut du fichier

| Réglage | Valeur par défaut |
|---|---|
| `RELAIS_ACTIF_HAUT` | `true` (mettre `false` si le module relais s'active à l'état bas) |
| Broches | DHT22 GPIO4, servos GPIO18 / GPIO19, relais GPIO26, « terminé » GPIO27, liaison série GPIO16 (RX) / GPIO17 (TX) |
| `HEURE_CYCLE`, `MINUTE_CYCLE` | 10:00 (heure de la Mauritanie = UTC) |
| `PAN_MIN/MAX`, `TILT_MIN/MAX` | limites des servos : à régler pour ne jamais forcer un axe |

## Comportement à la mise sous tension

Brancher la batterie (ou un reset) déclenche **un cycle tout de suite** : pratique pour vérifier
la station sur place. Ensuite, l'ESP32 reçoit l'heure exacte du Pi et se cale sur 10:00 chaque jour.
