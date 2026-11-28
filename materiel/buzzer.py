"""Alarme locale : buzzer 5 V commandé par un transistor 2N2222 sur GPIO22 (jamais en direct)."""
import logging
import time

journal = logging.getLogger("hreth.buzzer")


def sonner(duree_s=2.0, broche=22, bips=3) -> bool:
    try:
        from gpiozero import Buzzer
    except ImportError:
        journal.warning("gpiozero absent : buzzer non actionné")
        return False
    buzzer = Buzzer(broche)
    try:
        for _ in range(bips):
            buzzer.on()
            time.sleep(duree_s / (2 * bips))
            buzzer.off()
            time.sleep(duree_s / (2 * bips))
    finally:
        buzzer.close()
    return True
