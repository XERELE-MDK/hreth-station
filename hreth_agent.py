#!/usr/bin/env python3
"""HRETH-TECH - agent de pilotage en direct (appelé uniquement par le serveur Django).

Rôle : seul « propriétaire » de la caméra quand le site l'utilise ; flux vidéo MJPEG, analyse
en temps réel du carré central, photo + relevé, analyse d'une image envoyée, orientation de la
caméra (servos pan / tilt par l'ESP32, dans les limites de [servos]), liste FERMÉE d'actions
(aucune commande shell libre).

Sécurité :
  - chaque requête est signée par le serveur : en-têtes X-HRETH-Horodatage (secondes Unix) et
    X-HRETH-Signature = HMAC-SHA256(secret, "MÉTHODE\\nCHEMIN?REQUÊTE\\nHORODATAGE\\nSHA256(CORPS)") ;
    refus au-delà de 30 s d'écart (pas de rejeu) ; le secret ne circule jamais ;
  - seules les adresses de [agent] autorises peuvent se connecter (pas de pare-feu sur le Pi).

Caméra : ouverte à la demande, libérée après 30 s sans spectateur. Si le cycle automatique a
besoin de la caméra (fichier captures/camera.demande, créé par hreth_detect.photographier),
l'agent la libère aussitôt : le cycle passe en premier.

  python3 hreth_agent.py                   # réglages : section [agent] de station.ini
"""
import base64
import hashlib
import hmac
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from PIL import Image, UnidentifiedImageError

import hreth_envoi

ICI = os.path.dirname(os.path.abspath(__file__))
journal = logging.getLogger("hreth.agent")
ECART_MAX_S = 30
CORPS_MAX = 10 * 1024 * 1024                 # 10 Mo : image envoyée depuis le site
INACTIVITE_S = 30                            # caméra libérée après 30 s sans spectateur
IMAGE_PERIMEE_S = 4                          # plus vieille : la caméra est figée, on la relance
ECHECS_MAX = 10                              # captures ratées d'affilée avant de relancer la caméra


# ------------------------------------------------------------------ signature (même calcul côté Django)
def signature(secret: str, methode: str, chemin: str, horodatage: str, corps: bytes) -> str:
    message = f"{methode.upper()}\n{chemin}\n{horodatage}\n{hashlib.sha256(corps).hexdigest()}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


# ------------------------------------------------------------------ caméra
class CameraOccupee(Exception):
    pass


class CameraPi:
    """Picamera2 en mode vidéo 640×480 ; photo pleine résolution à la demande."""

    def __init__(self):
        from picamera2 import Picamera2
        self.cam = Picamera2()
        self.video = self.cam.create_video_configuration(main={"size": (640, 480), "format": "RGB888"})
        self.photo_conf = self.cam.create_still_configuration()
        self.cam.configure(self.video)
        self.cam.start()
        time.sleep(1)

    def image(self) -> Image.Image:
        # « RGB888 » de Picamera2 range les octets en B, G, R : on remet dans l'ordre R, G, B.
        return Image.fromarray(self.cam.capture_array()[..., ::-1])

    def photo(self, chemin: str) -> str:
        self.cam.switch_mode_and_capture_file(self.photo_conf, chemin)
        return chemin

    def fermer(self):
        try:
            self.cam.stop()
            self.cam.close()
        except Exception:
            pass


class GestionCamera:
    """Ouvre la caméra quand on en a besoin, partage la dernière image, la libère si personne ne
    regarde ou si le cycle automatique la réclame."""

    def __init__(self, dossier: str, fabrique=CameraPi, images_par_seconde=5):
        self.dossier = dossier
        self.fabrique = fabrique
        self.periode = 1 / max(1, images_par_seconde)
        self.verrou = threading.Lock()
        self.cam = None
        self.derniere_image = None          # PIL
        self.dernier_jpeg = None             # octets
        self.dernier_t = 0.0                 # instant de la dernière image réussie
        self.echecs = 0
        self.derniere_demande = 0.0
        self.fil = None
        self.erreur = None

    @property
    def demande_cycle(self) -> str:
        return os.path.join(self.dossier, "camera.demande")

    def cycle_prioritaire(self) -> bool:
        return os.path.exists(self.demande_cycle)

    def _ouvrir(self):
        if self.cycle_prioritaire():
            raise CameraOccupee("cycle automatique en cours : la caméra est à lui")
        if self.cam is None:
            self.cam = self.fabrique()
            self.fil = threading.Thread(target=self._capturer, daemon=True)
            self.fil.start()

    def _fermer(self):
        if self.cam is not None:
            self.cam.fermer()
            self.cam = None
            self.derniere_image = self.dernier_jpeg = None

    def _capturer(self):
        while True:
            with self.verrou:
                if self.cam is None:
                    return
                if self.cycle_prioritaire() or time.monotonic() - self.derniere_demande > INACTIVITE_S:
                    journal.info("caméra libérée (%s)", "cycle prioritaire" if self.cycle_prioritaire() else "inactivité")
                    self._fermer()
                    return
                try:
                    img = self.cam.image()
                    tampon = io.BytesIO()
                    img.save(tampon, "JPEG", quality=70)
                    self.derniere_image, self.dernier_jpeg, self.erreur = img, tampon.getvalue(), None
                    self.dernier_t, self.echecs = time.monotonic(), 0
                except Exception as e:           # une image ratée n'arrête pas le flux…
                    self.erreur = str(e)
                    self.echecs += 1
                    if self.echecs >= ECHECS_MAX:  # … mais dix d'affilée : on relance la caméra
                        journal.warning("caméra relancée après %d échecs (%s)", self.echecs, e)
                        self._fermer()
                        self.echecs = 0
                        return
            time.sleep(self.periode)

    def image(self, attente_s=5.0):
        """Dernière image récente (PIL, JPEG) ; ouvre ou relance la caméra si besoin.

        Jamais une image figée : si la dernière a plus de IMAGE_PERIMEE_S, on attend une nouvelle, et
        si le fil de capture est mort (caméra relancée après des échecs), on le redémarre."""
        if not self.verrou.acquire(timeout=attente_s):   # une photo pleine résolution peut durer ~2 s
            raise CameraOccupee("la caméra ne répond plus")
        try:
            self.derniere_demande = time.monotonic()
            if self.cam is not None and (self.fil is None or not self.fil.is_alive()):
                journal.warning("fil de capture arrêté : relance de la caméra")
                self._fermer()
            self._ouvrir()
        finally:
            self.verrou.release()
        fin = time.monotonic() + attente_s
        while (self.dernier_jpeg is None or time.monotonic() - self.dernier_t > IMAGE_PERIMEE_S) \
                and time.monotonic() < fin:
            time.sleep(0.05)
        if self.dernier_jpeg is None or time.monotonic() - self.dernier_t > IMAGE_PERIMEE_S:
            raise CameraOccupee(self.erreur or "la caméra ne donne plus d'image")
        return self.derniere_image, self.dernier_jpeg

    def photo(self, chemin: str) -> str:
        with self.verrou:
            self.derniere_demande = time.monotonic()
            self._ouvrir()
            return self.cam.photo(chemin)

    def etat(self) -> dict:
        return {"ouverte": self.cam is not None, "cycle_prioritaire": self.cycle_prioritaire(), "erreur": self.erreur}


# ------------------------------------------------------------------ analyse
class Analyseur:
    """Le modèle de feuille, chargé une seule fois ; une analyse à la fois."""

    def __init__(self, modele=None, etiquettes=None, threads=2):
        self.modele = modele or os.path.join(ICI, "tomato_resnet50_v1.tflite")
        self.etiquettes = etiquettes or os.path.join(ICI, "labels.txt")
        self.threads = threads
        self.verrou = threading.Lock()
        self.it = None

    def _charger(self):
        from hreth_detect import Interpreter
        self.it = Interpreter(model_path=self.modele, num_threads=self.threads)
        self.it.allocate_tensors()
        self.noms = [l.strip() for l in open(self.etiquettes, encoding="utf-8") if l.strip()]

    def feuille(self, img: Image.Image, recadrage=0.6, seuil=0.70) -> dict:
        """Analyse du carré central : contrôle de feuille, puis modèle si la feuille est exploitable."""
        from hreth_detect import NOMS_FR, verifier_feuille, vers_tenseur
        debut = time.perf_counter()
        l, h = img.size
        cote = int(min(l, h) * recadrage)
        g, hh = (l - cote) // 2, (h - cote) // 2
        carre = img.crop((g, hh, g + cote, hh + cote))
        ok, raison, mesures = verifier_feuille(carre)
        res = {"feuille": ok, "raison": raison or None, "controle": mesures,
               "cadre": {"x": g / l, "y": hh / h, "largeur": cote / l, "hauteur": cote / h},
               "classe": None, "nom": None, "confiance": None, "statut": "pas_de_feuille", "probas": {}}
        if ok:
            with self.verrou:
                if self.it is None:
                    self._charger()
                e, s = self.it.get_input_details()[0], self.it.get_output_details()[0]
                self.it.set_tensor(e["index"], vers_tenseur(carre))
                self.it.invoke()
                p = self.it.get_tensor(s["index"])[0]
            k = int(p.argmax())
            classe = self.noms[k]
            res.update(classe=classe, nom=NOMS_FR.get(classe, classe), confiance=round(float(p[k]), 3),
                       probas={n: round(float(v), 3) for n, v in zip(self.noms, p)},
                       statut="incertain" if p[k] < seuil else ("sain" if classe == "Tomato_healthy" else "maladie"))
        res["duree_ms"] = round(1000 * (time.perf_counter() - debut))
        return res


COTE_MIN_IMAGE = 128                         # en dessous, une image envoyée est trop petite pour une grille


def taille_case_pour(largeur: int, hauteur: int) -> int:
    """Côté de case pour une image envoyée depuis le site : la station utilise 224 px (photo de
    3280×2464 à 1 m), mais une image d'internet est souvent bien plus petite. On vise environ
    4 cases sur le petit côté, entre 32 et 224 px (le modèle redimensionne chaque case en 224)."""
    return max(32, min(224, min(largeur, hauteur) // 4))


def releve_parcelle(chemin_image: str, dossier: str, envoyer: bool, position=None, taille=224) -> dict:
    """Relevé complet (grille, score, carte de chaleur). Sans envoi, tout se passe dans un dossier
    temporaire, effacé ensuite : une photo d'essai ne fausse pas l'historique de la parcelle."""
    import hreth_parcelle
    temp = None if envoyer else tempfile.mkdtemp(prefix="hreth_direct_")
    try:
        r = hreth_parcelle.faire_releve(position=position, image=chemin_image, taille=taille,
                                        dossier=dossier if envoyer else temp, mettre_en_file=envoyer)
        carte = open(r["carte"], "rb").read()
        envoi = hreth_envoi.envoyer(60) if envoyer else None
    finally:
        if temp:
            shutil.rmtree(temp, ignore_errors=True)
    rel = r["releve"]
    return {"releve": {k: rel[k] for k in ("id", "horodatage", "position", "controle", "meteo", "resume", "grille")},
            "carte_jpeg": base64.b64encode(carte).decode(), "envoi": envoi}


# ------------------------------------------------------------------ climat (DHT22 sur GPIO4)
class Climat:
    """Dernière mesure du DHT22, gardée 10 s : le capteur demande au moins 2 s entre deux lectures,
    et plusieurs pages ouvertes ne doivent pas le solliciter chacune."""

    def __init__(self, lire=None, duree_cache_s=10):
        from materiel import climat
        self.lire = lire or climat.lire_dht
        self.duree = duree_cache_s
        self.verrou = threading.Lock()
        self.derniere, self.quand = None, 0.0

    def mesure(self) -> dict:
        with self.verrou:
            if self.derniere is None or time.monotonic() - self.quand > self.duree:
                self.derniere = {**self.lire(), "source": "DHT22 (GPIO4)",
                                 "mesure_le": datetime.now().astimezone().isoformat(timespec="seconds")}
                self.quand = time.monotonic()
            return dict(self.derniere)


# ------------------------------------------------------------------ servomoteurs (par l'ESP32)
class ServoIndisponible(Exception):
    """ESP32 absent, muet ou déjà occupé : l'agent répond 409 avec ce message."""


class Servos:
    """Oriente la caméra (pan / tilt) par l'ESP32 et retient la dernière position connue.

    Un seul mouvement à la fois (verrou) : deux pages ouvertes ne se battent pas pour la liaison série.
    Les limites sont celles de [servos] dans station.ini, gardées identiques à celles du firmware.
    """

    def __init__(self, config, ouvrir=None, reveiller=None, attente_reveil_s=2.0):
        s = config["servos"] if "servos" in config else {}
        self.limites = {"pan_min": int(s.get("pan_min", 0)), "pan_max": int(s.get("pan_max", 180)),
                        "tilt_min": int(s.get("tilt_min", 20)), "tilt_max": int(s.get("tilt_max", 140))}
        self.inverser = {"pan": s.get("inverser_pan", "non") == "oui", "tilt": s.get("inverser_tilt", "non") == "oui"}
        texte = config["cycle"].get("positions", "") if "cycle" in config else ""
        self.positions = []
        for morceau in texte.split(","):
            if morceau.count(":") == 2:
                nom, pan, tilt = morceau.strip().split(":")
                self.positions.append({"nom": nom, "pan": int(pan), "tilt": int(tilt)})
        self.ouvrir = ouvrir or (lambda: _esp32({"config": config}, attente_verrou_s=1.0))
        if reveiller is None:
            from materiel.esp32 import reveiller
        self.reveiller = reveiller
        self.attente_reveil_s = attente_reveil_s
        self.verrou = threading.Lock()
        self.pan = self.tilt = None

    def etat(self) -> dict:
        return {"pan": self.pan, "tilt": self.tilt, "connue": self.pan is not None,
                "limites": self.limites, "inverser": self.inverser, "positions": self.positions}

    def borner(self, pan: int, tilt: int) -> tuple[int, int]:
        L = self.limites
        return (max(L["pan_min"], min(L["pan_max"], pan)), max(L["tilt_min"], min(L["tilt_max"], tilt)))

    def _parler(self, f):
        """Ouvre la liaison, appelle f(esp), referme. Lève ServoIndisponible avec un message clair."""
        from materiel.esp32 import ESP32Occupe
        try:
            esp = self.ouvrir()
        except ESP32Occupe as e:
            raise ServoIndisponible(str(e))
        except Exception as e:                           # port série absent (UART non activé…)
            raise ServoIndisponible(f"ESP32 injoignable : {e}")
        try:
            return f(esp)
        except Exception as e:
            raise ServoIndisponible(f"l'ESP32 ne répond pas : {e}")
        finally:
            esp.fermer()

    def viser(self, pan: int, tilt: int) -> dict:
        pan, tilt = self.borner(pan, tilt)
        if not self.verrou.acquire(timeout=0.5):
            raise ServoIndisponible("un mouvement est déjà en cours")
        try:
            try:
                r = self._parler(lambda esp: esp.servo(pan, tilt))
            except ServoIndisponible as e:
                if "ne répond pas" not in str(e):
                    raise
                # ESP32 endormi : impulsion courte sur le fil GPIO17 -> GPIO27, puis un second essai
                journal.info("ESP32 muet : réveil par le fil puis nouvel essai")
                self.reveiller()
                time.sleep(self.attente_reveil_s)
                r = self._parler(lambda esp: esp.servo(pan, tilt))
            self.pan, self.tilt = int(r.get("pan", pan)), int(r.get("tilt", tilt))
            return self.etat()
        finally:
            self.verrou.release()

    def lire_position(self) -> None:
        """Position connue de l'ESP32 (firmware 1.1 : « bonjour » donne pan et tilt). Sans réveil, sans erreur."""
        if self.pan is not None or not self.verrou.acquire(blocking=False):
            return
        try:
            r = self._parler(lambda esp: esp.bonjour())
            if "pan" in r and "tilt" in r:
                self.pan, self.tilt = int(r["pan"]), int(r["tilt"])
        except ServoIndisponible:
            pass
        finally:
            self.verrou.release()

    def entretenir(self) -> bool:
        """Signe de vie « maintenance » : l'ESP32 garde le Pi allumé et reste à l'écoute 5 min de plus."""
        if not self.verrou.acquire(blocking=False):
            return False
        try:
            self._parler(lambda esp: esp.maintenance())
            return True
        except ServoIndisponible as e:
            journal.debug("maintenance ESP32 non envoyée : %s", e)
            return False
        finally:
            self.verrou.release()

    def position(self, nom: str) -> dict:
        for p in self.positions:
            if p["nom"] == nom:
                return self.viser(p["pan"], p["tilt"])
        raise ValueError(f"position {nom} absente de [cycle] positions dans station.ini")


# ------------------------------------------------------------------ actions (liste fermée)
def _executer(cmd, delai):
    p = subprocess.run(cmd, cwd=ICI, capture_output=True, text=True, timeout=delai)
    sortie = (p.stdout + ("\n" + p.stderr if p.stderr.strip() else "")).strip()
    if p.returncode != 0:
        raise RuntimeError(sortie[-4000:] or f"code de sortie {p.returncode}")
    return sortie


def _queue(chemin, n=50):
    try:
        return "".join(open(chemin, encoding="utf-8", errors="replace").readlines()[-n:]).strip() or "(vide)"
    except OSError:
        return "(fichier absent)"


def action_etat_pi(ctx):
    def lire(c, d=""):
        try:
            return open(c).read().strip()
        except OSError:
            return d
    temp = int(lire("/sys/class/thermal/thermal_zone0/temp", "0")) / 1000
    disque = shutil.disk_usage("/")
    mem = dict(l.split(":", 1) for l in lire("/proc/meminfo").splitlines() if ":" in l)
    dispo = int(mem.get("MemAvailable", "0 kB").split()[0]) // 1024
    allume = float(lire("/proc/uptime", "0").split()[0])
    return (f"Température du processeur : {temp:.1f} °C\n"
            f"Disque : {disque.free // 2**30} Go libres sur {disque.total // 2**30} Go\n"
            f"Mémoire disponible : {dispo} Mo\n"
            f"Allumé depuis : {int(allume // 3600)} h {int(allume % 3600 // 60)} min\n"
            f"Adresses : {_executer(['hostname', '-I'], 5)}")


def action_climat(ctx):
    from materiel import climat
    m = climat.lire_dht()
    return f"Température : {m['temperature_c']} °C\nHumidité : {m['humidite_pct']} %"


def _esp32(ctx, attente_verrou_s=10.0):
    from materiel.esp32 import ESP32
    c = ctx["config"]["esp32"]
    return ESP32(c["port"], int(c["vitesse"]), attente_verrou_s=attente_verrou_s)


def action_esp32_bonjour(ctx):
    esp = _esp32(ctx)
    try:
        return json.dumps(esp.bonjour(), ensure_ascii=False, indent=1)
    finally:
        esp.fermer()


def action_esp32_meteo(ctx):
    from materiel.esp32 import resume_climat
    esp = _esp32(ctx)
    try:
        r = resume_climat(esp.meteo(), datetime.now().astimezone())
    finally:
        esp.fermer()
    r.pop("mesures", None)
    return json.dumps(r, ensure_ascii=False, indent=1)


def _viser(nom):
    def action(ctx):
        try:
            return json.dumps(ctx["servos"].position(nom), ensure_ascii=False)
        except ServoIndisponible as e:
            raise RuntimeError(str(e))
    return action


def action_buzzer(ctx):
    from materiel import buzzer
    return "trois bips" if buzzer.sonner(1.5) else "gpiozero absent : buzzer non actionné"


def action_releve_envoi(ctx):
    chemin = os.path.join(tempfile.mkdtemp(prefix="hreth_photo_"), "photo.jpg")
    ctx["camera"].photo(chemin)
    r = releve_parcelle(chemin, ctx["dossier"], envoyer=True, position="pos0")
    res = r["releve"]["resume"]
    return f"Relevé {r['releve']['id']} : niveau {res['niveau']}, score max {res['score_max']}\nEnvoi : {r['envoi']}"


def action_sms_test(ctx):
    from materiel.gsm import GSM
    c = ctx["config"]["sms"]
    numeros = [n.strip() for n in c["numeros"].split(",") if n.strip()]
    if not numeros:
        raise RuntimeError("aucun numéro dans [sms] numeros")
    g = GSM(c["port"], int(c["vitesse"]))
    try:
        g.envoyer_sms(numeros[0], "HRETH : SMS de test depuis le site.")
    finally:
        g.fermer()
    return f"SMS de test envoyé à {numeros[0]}"


PY = sys.executable
ACTIONS = {
    # nom : (libellé, groupe, confirmation obligatoire, délai max en s, fonction)
    "etat_pi": ("État du Pi", "État", False, 10, action_etat_pi),
    "camera": ("Caméra détectée", "État", False, 15, lambda c: _executer(["rpicam-hello", "--list-cameras"], 15)),
    "file_envoi": ("File d'envoi", "État", False, 10, lambda c: json.dumps(hreth_envoi.etat(), ensure_ascii=False)),
    "dernier_cycle": ("Dernier cycle", "État", False, 5, lambda c: _queue(os.path.join(c["dossier"], "cycles.jsonl"), 1)),
    "journal": ("Journal (50 lignes)", "État", False, 5, lambda c: _queue(os.path.join(c["dossier"], "hreth.log"))),
    "climat": ("Climat (DHT22)", "État", False, 15, action_climat),
    "releve_envoi": ("Relevé + envoi", "Station", False, 180, action_releve_envoi),
    "cycle_complet": ("Cycle complet", "Station", False, 420,
                      lambda c: _executer([PY, "hreth_cycle.py", "--ne-pas-eteindre"], 420)[-4000:]),
    "renvoyer_file": ("Renvoyer la file", "Station", False, 150,
                      lambda c: json.dumps(hreth_envoi.envoyer(120), ensure_ascii=False)),
    "tests": ("Lancer les tests", "Station", False, 180,
              lambda c: _executer([PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"], 180)[-3000:]),
    "esp32_bonjour": ("ESP32 : bonjour", "ESP32", False, 15, action_esp32_bonjour),
    "esp32_meteo": ("ESP32 : météo 24 h", "ESP32", False, 20, action_esp32_meteo),
    "viser_pos0": ("Viser pos0", "ESP32", False, 20, _viser("pos0")),
    "viser_pos1": ("Viser pos1", "ESP32", False, 20, _viser("pos1")),
    "viser_pos2": ("Viser pos2", "ESP32", False, 20, _viser("pos2")),
    "buzzer": ("Test buzzer", "ESP32", False, 10, action_buzzer),
    "git_pull": ("Mettre à jour le code", "Maintenance", True, 120, lambda c: _executer(["git", "pull", "--ff-only"], 120)),
    "sms_test": ("SMS de test", "Maintenance", True, 60, action_sms_test),
    "redemarrer": ("Redémarrer le Pi", "Alimentation", True, 10,
                   lambda c: _executer(["sudo", "-n", "shutdown", "-r", "+0"], 10) or "redémarrage demandé"),
    "eteindre": ("Éteindre le Pi", "Alimentation", True, 10,
                 lambda c: _executer(["sudo", "-n", "shutdown", "-h", "+0"], 10) or "arrêt demandé"),
}


# ------------------------------------------------------------------ serveur HTTP
class Agent(BaseHTTPRequestHandler):
    server_version = "hreth-agent/1.0"
    ctx: dict = {}

    def log_message(self, fmt, *args):
        journal.info("%s %s", self.client_address[0], fmt % args)

    # -- réponses
    def _json(self, code, donnees):
        corps = json.dumps(donnees, ensure_ascii=False, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(corps)))
        self.end_headers()
        self.wfile.write(corps)

    def _erreur(self, code, message):
        self._json(code, {"erreur": message})

    # -- contrôle d'accès
    def _autoriser(self, corps: bytes) -> bool:
        c = self.ctx
        if self.client_address[0] not in c["autorises"]:
            self._erreur(403, "adresse non autorisée")
            return False
        ts = self.headers.get("X-HRETH-Horodatage", "")
        sig = self.headers.get("X-HRETH-Signature", "")
        try:
            ecart = abs(time.time() - int(ts))
        except ValueError:
            ecart = None
        if not c["secret"] or ecart is None or ecart > ECART_MAX_S or not hmac.compare_digest(
                sig, signature(c["secret"], self.command, self.path, ts, corps)):
            self._erreur(401, "signature absente, invalide ou trop ancienne")
            return False
        c["activite"] = time.monotonic()                # le site est ouvert : voir entretien()
        return True

    def _corps(self) -> bytes | None:
        n = int(self.headers.get("Content-Length") or 0)
        if n > CORPS_MAX:
            self._erreur(413, "corps trop gros (10 Mo au plus)")
            return None
        return self.rfile.read(n) if n else b""

    # -- routes
    def do_GET(self):
        if not self._autoriser(b""):
            return
        url = urlparse(self.path)
        q = parse_qs(url.query)
        cam = self.ctx["camera"]
        try:
            if url.path == "/etat":
                return self._json(200, {"en_ligne": True, "station": self.ctx["config"]["station"]["nom"],
                                        "heure": datetime.now().astimezone().isoformat(timespec="seconds"),
                                        "camera": cam.etat(), "temperature_cpu": _temperature_cpu()})
            if url.path == "/instantane":
                _, jpeg = cam.image()
                return self._jpeg(_reduire(jpeg, q))
            if url.path == "/flux":
                return self._flux(q)
            if url.path == "/climat":
                from materiel.climat import ErreurCapteur
                try:
                    return self._json(200, self.ctx["climat"].mesure())
                except ErreurCapteur as e:
                    return self._erreur(409, str(e))
            if url.path == "/analyse":
                img, _ = cam.image()
                return self._json(200, self.ctx["analyseur"].feuille(img))
            if url.path == "/servo":
                self.ctx["servos"].lire_position()
                return self._json(200, self.ctx["servos"].etat())
            if url.path == "/balayage":
                return self._json(200, self.ctx["balayage"].etat())
            if url.path == "/actions":
                return self._json(200, [{"nom": n, "libelle": a[0], "groupe": a[1], "confirmation": a[2],
                                         "delai_s": a[3]} for n, a in ACTIONS.items()])
            return self._erreur(404, "route inconnue")
        except CameraOccupee as e:
            return self._erreur(409, str(e))

    def do_POST(self):
        corps = self._corps()
        if corps is None or not self._autoriser(corps):
            return
        url = urlparse(self.path)
        q = parse_qs(url.query)
        try:
            if url.path == "/photo":
                chemin = os.path.join(tempfile.mkdtemp(prefix="hreth_photo_"), "photo.jpg")
                self.ctx["camera"].photo(chemin)
                envoyer = q.get("envoyer", ["0"])[0] == "1"
                return self._json(200, releve_parcelle(chemin, self.ctx["dossier"], envoyer,
                                                       q.get("position", ["pos0"])[0]))
            if url.path == "/image":
                try:
                    img = Image.open(io.BytesIO(corps))
                    img.verify()
                    img = Image.open(io.BytesIO(corps)).convert("RGB")
                except (UnidentifiedImageError, OSError):
                    return self._erreur(400, "ce fichier n'est pas une image lisible (JPEG ou PNG)")
                if min(img.size) < COTE_MIN_IMAGE:
                    return self._erreur(400, f"image trop petite ({img.size[0]}×{img.size[1]} px) : "
                                             f"au moins {COTE_MIN_IMAGE} px de côté")
                if q.get("mode", ["feuille"])[0] == "parcelle":
                    chemin = os.path.join(tempfile.mkdtemp(prefix="hreth_image_"), "image.jpg")
                    img.save(chemin, "JPEG", quality=92)
                    return self._json(200, releve_parcelle(chemin, self.ctx["dossier"], envoyer=False,
                                                           taille=taille_case_pour(*img.size)))
                return self._json(200, self.ctx["analyseur"].feuille(img, recadrage=1.0))
            if url.path.startswith("/actions/"):
                return self._action(url.path.split("/", 2)[2], q)
            if url.path == "/servo":
                return self._servo(corps)
            if url.path == "/balayage":
                return self._balayage(corps)
            return self._erreur(404, "route inconnue")
        except (CameraOccupee, ServoIndisponible) as e:
            return self._erreur(409, str(e))
        except ValueError as e:                  # donnée refusée (image inadaptée…) : message clair
            return self._erreur(400, str(e))
        except (Exception, SystemExit) as e:     # jamais de connexion coupée sans réponse
            journal.exception("échec %s", url.path)
            return self._erreur(500, f"erreur de l'agent : {e}")

    def _balayage(self, corps: bytes):
        """Séquence d'analyse : {"colonnes": 3, "lignes": 2, "pas_pan": 20, "pas_tilt": 20, "pan": 60,
        "tilt": 50, "envoyer": false}, tout facultatif (défauts : [balayage] de station.ini). Répond 202
        tout de suite ; le site suit l'avancement par GET /balayage."""
        if self.ctx["camera"].cycle_prioritaire():
            raise CameraOccupee("cycle automatique en cours : la caméra est à lui")
        try:
            demande = json.loads(corps or b"{}")
        except ValueError:
            return self._erreur(400, "corps JSON invalide")
        if not isinstance(demande, dict):
            return self._erreur(400, "corps JSON invalide")
        try:
            return self._json(202, self.ctx["balayage"].lancer(demande))
        except RuntimeError as e:                # une séquence tourne déjà
            return self._erreur(409, str(e))

    def _servo(self, corps: bytes):
        """{"pan": 90, "tilt": 60} (degrés, bornés aux limites) ou {"position": "pos1"} (station.ini)."""
        try:
            d = json.loads(corps or b"{}")
        except json.JSONDecodeError:
            return self._erreur(400, "corps JSON attendu")
        servos = self.ctx["servos"]
        if isinstance(d, dict) and isinstance(d.get("position"), str):
            return self._json(200, servos.position(d["position"]))
        if not (isinstance(d, dict) and all(type(d.get(k)) is int for k in ("pan", "tilt"))):
            return self._erreur(400, "donner pan et tilt en degrés entiers, ou une position")
        return self._json(200, servos.viser(d["pan"], d["tilt"]))

    def _action(self, nom, q):
        if nom not in ACTIONS:
            return self._erreur(404, f"action inconnue : {nom}")
        libelle, _, confirmation, delai, fonction = ACTIONS[nom]
        if confirmation and q.get("confirmation", ["0"])[0] != "1":
            return self._erreur(409, f"« {libelle} » demande une confirmation")
        debut = time.perf_counter()
        try:
            sortie, ok = fonction(self.ctx), True
        except subprocess.TimeoutExpired:
            sortie, ok = f"délai dépassé ({delai} s)", False
        except Exception as e:
            sortie, ok = str(e), False
        return self._json(200, {"action": nom, "ok": ok, "sortie": str(sortie)[-8000:],
                                "duree_ms": round(1000 * (time.perf_counter() - debut))})

    def _jpeg(self, octets):
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(octets)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(octets)

    def _flux(self, q):
        """MJPEG : une image après l'autre, tant que le navigateur reste connecté (2 min au plus)."""
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=hrethimage")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        cam, fin = self.ctx["camera"], time.monotonic() + float(q.get("duree", ["120"])[0])
        periode = 0.5 if q.get("qualite", ["normale"])[0] == "basse" else cam.periode
        try:
            while time.monotonic() < fin:
                _, jpeg = cam.image()
                jpeg = _reduire(jpeg, q)
                self.wfile.write(b"--hrethimage\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                 + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n")
                time.sleep(periode)
        except (BrokenPipeError, ConnectionResetError, CameraOccupee):
            pass


def _reduire(jpeg: bytes, q) -> bytes:
    if q.get("qualite", ["normale"])[0] != "basse":
        return jpeg
    img = Image.open(io.BytesIO(jpeg))
    img.thumbnail((320, 240))
    t = io.BytesIO()
    img.save(t, "JPEG", quality=60)
    return t.getvalue()


def _temperature_cpu():
    try:
        return round(int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000, 1)
    except (OSError, ValueError):
        return None


def creer_serveur(config, camera=None, analyseur=None, hote="0.0.0.0", port=None, climat=None, servos=None,
                  balayage=None):
    a = config["agent"]
    dossier = config["stockage"]["dossier"]
    os.makedirs(dossier, exist_ok=True)
    Agent.ctx = {
        "config": config, "dossier": dossier, "secret": a.get("secret", ""),
        "autorises": {x.strip() for x in a.get("autorises", "").split(",") if x.strip()},
        "camera": camera or GestionCamera(dossier, images_par_seconde=int(a.get("images_par_seconde", "5"))),
        "analyseur": analyseur or Analyseur(),
        "climat": climat or Climat(),
        "servos": servos or Servos(config),
    }
    from hreth_balayage import Balayage, lire_reglages
    Agent.ctx["balayage"] = balayage or Balayage(
        Agent.ctx["camera"], Agent.ctx["servos"],
        lambda chemin, envoyer, position, taille: releve_parcelle(chemin, dossier, envoyer, position, taille),
        lire_reglages(config))
    return ThreadingHTTPServer((hote, int(port if port is not None else a.get("port", "8765"))), Agent)


def entretien(ctx, periode_s=60, fenetre_s=300, arret=None):
    """Tant que le site a parlé à l'agent depuis moins de 5 min, « maintenance » à l'ESP32 chaque minute :
    il garde le Pi allumé et reste à l'écoute des servos. Site fermé : plus rien, l'ESP32 reprend son cycle."""
    arret = arret or threading.Event()
    while not arret.wait(periode_s):
        if time.monotonic() - ctx.get("activite", float("-inf")) <= fenetre_s:
            ctx["servos"].entretenir()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    config = hreth_envoi.lire_config()
    if not config["agent"].get("secret"):
        raise SystemExit("[agent] secret vide dans station.ini : le donner avec « manage.py configurer_agent »")
    serveur = creer_serveur(config)
    if config["esp32"].get("actif", "oui") == "oui":
        threading.Thread(target=entretien, args=(Agent.ctx,), daemon=True, name="maintenance-esp32").start()
    journal.info("agent prêt sur le port %s (adresses autorisées : %s)", serveur.server_address[1],
                 ", ".join(sorted(Agent.ctx["autorises"])))
    serveur.serve_forever()


if __name__ == "__main__":
    main()
