"""Température et humidité d'un DHT22 branché directement sur le Pi.

Câblage (voir le README) : VCC → broche 1 (3,3 V, JAMAIS 5 V : le GPIO ne supporte pas 5 V),
GND → broche 6, DATA → broche 7 (GPIO4), résistance de 10 kΩ entre DATA et 3,3 V.

Lecture par le pilote du noyau Linux, plus fiable qu'un programme qui lit la broche lui-même :
dans /boot/firmware/config.txt, `dtoverlay=dht11,gpiopin=4` (ce pilote gère aussi le DHT22),
puis redémarrage. Les valeurs apparaissent dans /sys/bus/iio/devices/iio:deviceN/.
"""
import glob
import os
import time

RACINE_IIO = "/sys/bus/iio/devices"


class ErreurCapteur(Exception):
    pass


def trouver_capteur(racine=RACINE_IIO) -> str | None:
    """Dossier IIO du capteur DHT, ou None s'il n'est pas déclaré (overlay absent)."""
    for dossier in sorted(glob.glob(os.path.join(racine, "iio:device*"))):
        try:
            nom = open(os.path.join(dossier, "name"), encoding="ascii").read().strip()
        except OSError:
            continue
        if nom.startswith("dht11"):
            return dossier
    return None


def lire_dht(racine=RACINE_IIO, essais=4, pause_s=2.2) -> dict:
    """{"temperature_c", "humidite_pct"} ; le DHT22 rate parfois une lecture : on réessaie
    (il faut 2 s entre deux lectures)."""
    dossier = trouver_capteur(racine)
    if dossier is None:
        raise ErreurCapteur("capteur DHT introuvable : ajouter « dtoverlay=dht11,gpiopin=4 » "
                            "dans /boot/firmware/config.txt puis redémarrer")
    derniere = None
    for essai in range(essais):
        try:
            t = int(open(os.path.join(dossier, "in_temp_input")).read()) / 1000
            h = int(open(os.path.join(dossier, "in_humidityrelative_input")).read()) / 1000
            if -40 <= t <= 80 and 0 <= h <= 100:
                return {"temperature_c": round(t, 1), "humidite_pct": round(h, 1)}
            derniere = f"valeur hors limites ({t} °C, {h} %)"
        except OSError as e:                  # EIO / ETIMEDOUT : lecture ratée, normal de temps en temps
            derniere = str(e)
        if essai < essais - 1:
            time.sleep(pause_s)
    raise ErreurCapteur(f"lecture du DHT22 impossible ({derniere})")
