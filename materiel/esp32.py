"""Dialogue avec l'ESP32 (liaison série UART3 du Pi : GPIO4 TX, GPIO5 RX).

Une commande JSON par ligne, une réponse JSON par ligne (voir firmware/hreth_esp32).
Les lignes qui ne commencent pas par « { » sont des messages de débogage : ignorées.
"""
import json
import logging
import time
from datetime import datetime, timedelta

journal = logging.getLogger("hreth.esp32")


class ErreurESP32(Exception):
    pass


class ESP32:
    def __init__(self, port="/dev/ttyAMA3", vitesse=115200, delai_s=4.0, liaison=None):
        if liaison is None:
            import serial                                # pyserial, seulement sur le Pi
            liaison = serial.Serial(port, vitesse, timeout=0.2)
        self.liaison = liaison
        self.delai_s = delai_s

    def commande(self, cmd: dict, delai_s: float | None = None) -> dict:
        if hasattr(self.liaison, "reset_input_buffer"):
            self.liaison.reset_input_buffer()
        self.liaison.write((json.dumps(cmd) + "\n").encode())
        fin = time.monotonic() + (delai_s or self.delai_s)
        while time.monotonic() < fin:
            ligne = self.liaison.readline().decode("utf-8", "replace").strip()
            if not ligne.startswith("{"):
                if ligne:
                    journal.debug("ESP32 : %s", ligne)
                continue
            try:
                reponse = json.loads(ligne)
            except json.JSONDecodeError:
                continue
            if not reponse.get("ok", False):
                raise ErreurESP32(reponse.get("erreur", "refus de l'ESP32"))
            return reponse
        raise ErreurESP32(f"pas de réponse de l'ESP32 à {cmd.get('cmd')}")

    def bonjour(self) -> dict:
        return self.commande({"cmd": "bonjour"})

    def regler_heure(self, quand: datetime) -> None:
        self.commande({"cmd": "heure", "epoch": int(quand.timestamp())})

    def meteo(self) -> dict:
        return self.commande({"cmd": "meteo"}, delai_s=12)   # 96 mesures + une lecture fraîche

    def servo(self, pan: int, tilt: int) -> dict:
        return self.commande({"cmd": "servo", "pan": int(pan), "tilt": int(tilt)}, delai_s=10)

    def termine(self) -> dict:
        return self.commande({"cmd": "termine"})

    def fermer(self):
        try:
            self.liaison.close()
        except Exception:
            pass


def signal_termine(broche=17, duree_s=1.0) -> bool:
    """Signal « terminé » sur le fil GPIO17 -> GPIO27 de l'ESP32 (secours si la liaison série tombe)."""
    try:
        from gpiozero import OutputDevice
    except ImportError:
        journal.warning("gpiozero absent : signal « terminé » par fil non envoyé")
        return False
    sortie = OutputDevice(broche)
    sortie.on()
    time.sleep(duree_s)                  # l'ESP32 retient le signal dès qu'il le voit
    sortie.close()
    return True


def resume_climat(reponse: dict, maintenant: datetime, seuil_humide=90.0) -> dict:
    """Transforme la réponse « meteo » de l'ESP32 en mesures datées et en résumé sur 24 h.

    L'ESP32 donne l'âge de chaque mesure (« il y a N s ») : l'heure exacte vient de la DS3231 du Pi.
    """
    intervalle_h = reponse.get("intervalle_s", 900) / 3600
    mesures = [{"horodatage": maintenant - timedelta(seconds=m["il_y_a_s"]), "t": m["t"], "h": m["h"]}
               for m in reponse.get("mesures", [])]
    recentes = [m for m in mesures if maintenant - m["horodatage"] <= timedelta(hours=24)]
    actuelle = reponse.get("actuelle") or (recentes[-1] if recentes else None)
    return {
        "mesures": mesures,
        "temperature_c": actuelle["t"] if actuelle else None,
        "humidite_pct": actuelle["h"] if actuelle else None,
        "heures_humides_24h": round(sum(intervalle_h for m in recentes if m["h"] >= seuil_humide), 2)
        if recentes else None,
        "t_min_24h": min((m["t"] for m in recentes), default=None),
        "t_max_24h": max((m["t"] for m in recentes), default=None),
        "mesures_24h": len(recentes),
    }
