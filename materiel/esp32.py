"""Dialogue avec l'ESP32 (liaison série UART0 du Pi : GPIO14 TX -> GPIO16 de l'ESP32, GPIO15 RX <- GPIO17).

Une commande JSON par ligne, une réponse JSON par ligne (voir firmware/hreth_esp32).
Les lignes qui ne commencent pas par « { » sont des messages de débogage : ignorées.
"""
import fcntl
import json
import logging
import os
import tempfile
import time
from datetime import datetime, timedelta

journal = logging.getLogger("hreth.esp32")


class ErreurESP32(Exception):
    pass


class ESP32Occupe(ErreurESP32):
    """Le port série est déjà pris (cycle automatique ou autre mouvement en cours)."""


VERROU = os.path.join(tempfile.gettempdir(), "hreth-esp32.verrou")


class ESP32:
    def __init__(self, port="/dev/serial0", vitesse=115200, delai_s=4.0, liaison=None, attente_verrou_s=10.0):
        """attente_verrou_s : le cycle et l'agent ne parlent jamais à l'ESP32 en même temps (verrou fichier)."""
        self.verrou = None
        if liaison is None:
            self.verrou = _prendre_verrou(attente_verrou_s)
            try:
                import serial                            # pyserial, seulement sur le Pi
                liaison = serial.Serial(port, vitesse, timeout=0.2)
            except Exception:
                self._lacher_verrou()
                raise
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

    def maintenance(self) -> dict:
        """Le site est ouvert : l'ESP32 repousse la coupure du Pi de 5 min (2 h au plus)."""
        return self.commande({"cmd": "maintenance"}, delai_s=2)

    def termine(self) -> dict:
        return self.commande({"cmd": "termine"})

    def _lacher_verrou(self):
        if self.verrou is not None:
            try:
                fcntl.flock(self.verrou, fcntl.LOCK_UN)
                self.verrou.close()
            except OSError:
                pass
            self.verrou = None

    def fermer(self):
        try:
            self.liaison.close()
        except Exception:
            pass
        self._lacher_verrou()


def _prendre_verrou(attente_s: float):
    f = open(VERROU, "a")
    fin = time.monotonic() + attente_s
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            if time.monotonic() >= fin:
                f.close()
                raise ESP32Occupe("liaison avec l'ESP32 déjà utilisée (cycle automatique en cours ?)")
            time.sleep(0.1)


def reveiller(broche=17, duree_s=0.15) -> bool:
    """Impulsion COURTE sur le fil GPIO17 -> GPIO27 : réveille l'ESP32 endormi (firmware 1.1).

    Plus courte que 0,5 s, elle n'est jamais prise pour « terminé » par un ESP32 déjà éveillé.
    """
    try:
        from gpiozero import OutputDevice
    except ImportError:
        journal.warning("gpiozero absent : réveil de l'ESP32 par le fil impossible")
        return False
    sortie = OutputDevice(broche)
    sortie.on()
    time.sleep(duree_s)
    sortie.close()
    return True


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
