"""Liaison série ESP32, résumé du climat, SMS : sans matériel."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from materiel.esp32 import ESP32, ErreurESP32, resume_climat
from materiel.gsm import GSM, texte_gsm


class FausseLiaison:
    """Une liaison série qui répond comme le firmware de l'ESP32."""

    def __init__(self, reponses):
        self.reponses = reponses          # commande -> liste de lignes renvoyées
        self.recu = []
        self.a_lire = []

    def write(self, octets):
        cmd = json.loads(octets.decode())
        self.recu.append(cmd)
        self.a_lire += [ligne.encode() + b"\n" for ligne in self.reponses.get(cmd["cmd"], [])]

    def readline(self):
        return self.a_lire.pop(0) if self.a_lire else b""

    def reset_input_buffer(self):
        pass


def test_esp32_ignore_le_debogage_et_lit_le_json():
    liaison = FausseLiaison({"servo": ["# mouvement en cours", '{"ok":true,"pan":90,"tilt":60}']})
    assert ESP32(liaison=liaison).servo(90, 60) == {"ok": True, "pan": 90, "tilt": 60}
    assert liaison.recu == [{"cmd": "servo", "pan": 90, "tilt": 60}]


def test_esp32_refus_et_silence():
    esp = ESP32(liaison=FausseLiaison({"meteo": ['{"ok":false,"erreur":"commande inconnue"}']}), delai_s=0.2)
    with pytest.raises(ErreurESP32, match="inconnue"):
        esp.meteo()
    with pytest.raises(ErreurESP32, match="pas de réponse"):
        esp.commande({"cmd": "bonjour"}, delai_s=0.2)


def test_resume_climat_sur_24_h():
    maintenant = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)
    reponse = {"intervalle_s": 900, "actuelle": {"t": 27.5, "h": 61.0}, "mesures": [
        {"il_y_a_s": 30 * 3600, "t": 15.0, "h": 99.0},      # plus de 24 h : ignorée pour le résumé
        {"il_y_a_s": 8 * 3600, "t": 19.0, "h": 95.0},
        {"il_y_a_s": 7 * 3600, "t": 18.5, "h": 92.0},
        {"il_y_a_s": 1 * 3600, "t": 26.0, "h": 70.0},
    ]}
    c = resume_climat(reponse, maintenant)
    assert c["heures_humides_24h"] == 0.5                  # 2 mesures >= 90 % x 15 min
    assert (c["t_min_24h"], c["t_max_24h"], c["mesures_24h"]) == (18.5, 26.0, 3)
    assert (c["temperature_c"], c["humidite_pct"]) == (27.5, 61.0)
    assert c["mesures"][1]["horodatage"] == maintenant - timedelta(hours=8)


def test_texte_gsm():
    assert texte_gsm("Alerte : feuillage jauni à 94 % ") == "Alerte : feuillage jauni a 94 % "
    assert len(texte_gsm("x" * 300)) == 160


class FauxModem:
    """Répond aux commandes AT comme un SIM800L."""

    def __init__(self):
        self.envoye = b""
        self.tampon = b""

    def write(self, octets):
        self.envoye += octets
        if octets.endswith(b"\x1a"):
            self.tampon += b"\r\n+CMGS: 12\r\n\r\nOK\r\n"
        elif octets.startswith(b"AT+CMGS="):
            self.tampon += b"\r\n> "
        else:
            self.tampon += b"\r\nOK\r\n"

    def read(self, n):
        sortie, self.tampon = self.tampon[:n], self.tampon[n:]
        return sortie


def test_gsm_envoie_un_sms():
    modem = FauxModem()
    GSM(liaison=modem).envoyer_sms("+22212345678", "Risque élevé")
    assert b'AT+CMGF=1\r' in modem.envoye
    assert b'AT+CMGS="+22212345678"\r' in modem.envoye
    assert modem.envoye.endswith(b"Risque eleve\x1a")
