"""Heure de la station.

Avec `dtoverlay=i2c-rtc,ds3231` dans config.txt, Linux lit la DS3231 au démarrage : l'heure du
système est donc juste même sans réseau. On vérifie seulement qu'elle est plausible avant de la
transmettre à l'ESP32 (une pile de DS3231 vide ramène en 2000 ou en 1970).
"""
from datetime import datetime

ANNEE_MIN = 2026


def maintenant() -> datetime:
    return datetime.now().astimezone()


def heure_fiable(quand: datetime | None = None) -> bool:
    return (quand or maintenant()).year >= ANNEE_MIN
