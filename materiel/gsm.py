"""SMS par le module SIM800L (UART5 du Pi : GPIO12 TX, GPIO13 RX, /dev/ttyAMA5, commandes AT).

Le SIM800L ne marche qu'en 2G. Le texte est mis en alphabet GSM simple (sans accents)
et limité à 160 caractères : un seul SMS, lisible sur tous les téléphones.
"""
import logging
import time
import unicodedata

journal = logging.getLogger("hreth.gsm")


class ErreurGSM(Exception):
    pass


def texte_gsm(texte: str, maximum=160) -> str:
    sans_accents = unicodedata.normalize("NFKD", texte).encode("ascii", "ignore").decode()
    propre = "".join(c for c in sans_accents if 32 <= ord(c) < 127)
    return propre[:maximum]


class GSM:
    def __init__(self, port="/dev/ttyAMA5", vitesse=9600, liaison=None):
        if liaison is None:
            import serial
            liaison = serial.Serial(port, vitesse, timeout=0.5)
        self.liaison = liaison

    def _lire_jusqua(self, attendus, delai_s) -> str:
        recu = ""
        fin = time.monotonic() + delai_s
        while time.monotonic() < fin:
            recu += self.liaison.read(256).decode("ascii", "replace")
            if "ERROR" in recu:
                raise ErreurGSM(recu.strip())
            if any(a in recu for a in attendus):
                return recu
        raise ErreurGSM(f"pas de réponse ({' / '.join(attendus)}) : {recu.strip()!r}")

    def at(self, commande: str, attendus=("OK",), delai_s=5.0) -> str:
        self.liaison.write((commande + "\r").encode("ascii"))
        return self._lire_jusqua(attendus, delai_s)

    def pret(self) -> bool:
        """Le module répond et la carte SIM est inscrite sur le réseau."""
        self.at("AT")
        inscription = self.at("AT+CREG?")
        return ",1" in inscription or ",5" in inscription    # 1 = réseau local, 5 = itinérance

    def envoyer_sms(self, numero: str, texte: str) -> None:
        self.at("AT")
        self.at("AT+CMGF=1")                                  # mode texte
        self.at('AT+CSCS="GSM"')
        self.at(f'AT+CMGS="{numero}"', attendus=(">",))
        self.liaison.write(texte_gsm(texte).encode("ascii") + b"\x1a")   # Ctrl-Z = envoyer
        self._lire_jusqua(("+CMGS",), delai_s=40)              # le réseau 2G peut être lent
        journal.info("SMS envoyé à %s", numero)

    def fermer(self):
        try:
            self.liaison.close()
        except Exception:
            pass
