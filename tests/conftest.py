"""Tests de la station sans matériel : l'ESP32 et le SIM800L sont simulés.

  .venv/bin/pytest -q tests        (sur le PC ou sur le Pi, depuis le dossier hreth/)
"""
import configparser
import os
import sys

import numpy as np
import pytest
from PIL import Image

RACINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RACINE)


@pytest.fixture(autouse=True)
def sans_vrai_dht(tmp_path_factory, monkeypatch):
    """Les tests ne lisent jamais le vrai DHT22 du Pi : par défaut, le pilote est cherché dans un dossier
    vide (capteur absent). Un test qui veut un capteur passe sa propre racine (voir faux_capteur)."""
    from materiel import climat
    vide = tmp_path_factory.mktemp("iio_vide")
    original = climat.lire_dht

    def lire_dht(racine=vide, *args, **kwargs):
        return original(racine, *args, **kwargs)
    monkeypatch.setattr(climat, "lire_dht", lire_dht)


@pytest.fixture
def config(tmp_path, monkeypatch):
    """Un station.ini de test : dossier temporaire, pas de serveur, deux positions, un numéro."""
    import hreth_envoi
    ini = tmp_path / "station.ini"
    ini.write_text(f"""[station]
nom = HRETH-TEST
[stockage]
dossier = {tmp_path / 'captures'}
[cycle]
positions = pos0:90:60, pos1:60:50
attente_servo_s = 0
sans_modele = oui
[sms]
numeros = +22212345678
""", encoding="utf-8")
    monkeypatch.setattr(hreth_envoi, "FICHIER_CONFIG", str(ini))
    return hreth_envoi.lire_config()


def image_parcelle(chemin, couleur, graine=0):
    """Une « parcelle » texturée de 5 x 4 cases (1120 x 896), feuillage de la couleur donnée."""
    rng = np.random.default_rng(graine)
    a = np.ones((896, 1120, 3), np.float32) * couleur + rng.normal(0, 22, (896, 1120, 3))
    Image.fromarray(np.clip(a, 0, 255).astype("uint8")).save(chemin, quality=90)
    return str(chemin)


@pytest.fixture
def parcelle_jaunie(tmp_path):
    return image_parcelle(tmp_path / "jaunie.jpg", (175, 185, 70))


@pytest.fixture
def parcelle_verte(tmp_path):
    return image_parcelle(tmp_path / "verte.jpg", (60, 135, 45))


class FauxESP32:
    """Joue le rôle de materiel.esp32.ESP32 et note les commandes reçues."""

    def __init__(self, humidite=95.0, en_panne=False):
        self.appels = []
        self.humidite = humidite
        self.en_panne = en_panne

    def _noter(self, *appel):
        self.appels.append(appel)
        if self.en_panne:
            raise RuntimeError("ESP32 muet")

    def bonjour(self):
        self._noter("bonjour")
        return {"ok": True, "version": "1.0"}

    def regler_heure(self, quand):
        self._noter("heure")

    def meteo(self):
        self._noter("meteo")
        # 96 mesures, une toutes les 15 min ; humidité forte la nuit (les 48 plus anciennes)
        mesures = [{"il_y_a_s": (96 - k) * 900, "t": 22.0 + k / 10,
                    "h": self.humidite if k < 48 else 55.0} for k in range(96)]
        return {"ok": True, "intervalle_s": 900, "mesures": mesures, "actuelle": {"t": 27.0, "h": 60.0}}

    def servo(self, pan, tilt):
        self._noter("servo", pan, tilt)
        return {"ok": True, "pan": pan, "tilt": tilt}

    def maintenance(self):
        self._noter("maintenance")
        return {"ok": True, "reste_s": 300}

    def fermer(self):
        pass

    def termine(self):
        self._noter("termine")
        return {"ok": True}


class FauxGSM:
    def __init__(self):
        self.sms = []

    def envoyer_sms(self, numero, texte):
        self.sms.append((numero, texte))
