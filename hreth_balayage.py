"""HRETH-TECH - séquence d'analyse : balayer une surface avec la caméra, assembler, analyser.

La caméra est collée sur les servos pan / tilt. Depuis une position de départ, la séquence parcourt
une grille de positions en serpentin (pas de grand retour brusque), prend une photo à chaque arrêt,
assemble les photos en une seule image (OpenCV, sinon simple mosaïque), puis lance l'analyse de
parcelle habituelle (grille de cases, modèle, score de risque, carte de chaleur) sur l'image assemblée.
Elle revient ensuite à la position de départ.

Utilisée par hreth_agent.py (bouton « Séquence d'analyse » du site), une séquence à la fois.
"""
import base64
import io
import logging
import os
import shutil
import tempfile
import threading
import time
import uuid

from PIL import Image

journal = logging.getLogger("hreth.balayage")

LARGEUR_ASSEMBLAGE = 1640        # photos réduites de moitié (3280 -> 1640) : assemblage rapide sur le Pi
LARGEUR_APERCU = 1600            # image assemblée renvoyée au site
COLONNES_MAX, LIGNES_MAX = 5, 4  # au plus 20 photos (environ 3 min)


def lire_reglages(config) -> dict:
    s = config["balayage"] if "balayage" in config else {}
    depart = s.get("depart", "60:50").split(":")
    return {"pan": int(depart[0]), "tilt": int(depart[1]),
            "colonnes": int(s.get("colonnes", "3")), "lignes": int(s.get("lignes", "2")),
            "pas_pan": int(s.get("pas_pan", "20")), "pas_tilt": int(s.get("pas_tilt", "20")),
            "attente_s": float(s.get("attente_s", "2.0"))}


def valider(demande: dict, defauts: dict) -> dict:
    """Mélange la demande du site et les réglages de station.ini ; ValueError si une valeur est hors bornes."""
    r = dict(defauts)
    for cle in ("pan", "tilt", "colonnes", "lignes", "pas_pan", "pas_tilt"):
        if cle in demande and demande[cle] is not None:
            v = demande[cle]
            if not isinstance(v, int) or isinstance(v, bool):
                raise ValueError(f"« {cle} » doit être un nombre entier")
            r[cle] = v
    if not (1 <= r["colonnes"] <= COLONNES_MAX and 1 <= r["lignes"] <= LIGNES_MAX):
        raise ValueError(f"grille de 1×1 à {COLONNES_MAX}×{LIGNES_MAX} photos")
    if r["colonnes"] * r["lignes"] < 2:
        raise ValueError("au moins 2 photos pour une séquence")
    if not (1 <= r["pas_pan"] <= 60 and 1 <= r["pas_tilt"] <= 60):
        raise ValueError("pas entre 1 et 60°")
    if not (0 <= r["pan"] <= 180 and 0 <= r["tilt"] <= 180):
        raise ValueError("position de départ entre 0 et 180°")
    r["envoyer"] = bool(demande.get("envoyer", False))
    return r


def positions(r: dict) -> list[tuple[int, int]]:
    """Grille en serpentin à partir du départ : pan croissant sur la 1re ligne, décroissant sur la 2e…"""
    pts = []
    for i in range(r["lignes"]):
        cols = range(r["colonnes"]) if i % 2 == 0 else reversed(range(r["colonnes"]))
        for j in cols:
            pts.append((r["pan"] + j * r["pas_pan"], r["tilt"] + i * r["pas_tilt"]))
    return pts


def mosaique(images: list[Image.Image], colonnes: int, lignes: int, ordre: list[int]) -> Image.Image:
    """Repli sans OpenCV (ou si l'assemblage échoue) : photos côte à côte, dans l'ordre de la grille."""
    l, h = images[0].size
    toile = Image.new("RGB", (l * colonnes, h * lignes))
    for k, img in zip(ordre, images):
        i, j = divmod(k, colonnes)
        toile.paste(img.resize((l, h)), (j * l, i * h))
    return toile


def assembler(images: list[Image.Image]) -> Image.Image | None:
    """Assemblage OpenCV (Stitcher). None si OpenCV manque ou si les photos ne se recouvrent pas assez."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        journal.warning("OpenCV absent : mosaïque simple")
        return None
    tableaux = [cv2.cvtColor(np.asarray(i), cv2.COLOR_RGB2BGR) for i in images]
    for mode in (cv2.Stitcher_PANORAMA, cv2.Stitcher_SCANS):
        s = cv2.Stitcher_create(mode)
        try:
            code, pano = s.stitch(tableaux)
        except cv2.error as e:
            journal.warning("assemblage (mode %s) : %s", mode, e)
            continue
        if code == cv2.Stitcher_OK and pano is not None and pano.size:
            gris = cv2.cvtColor(pano, cv2.COLOR_BGR2GRAY)
            x, y, w, h = cv2.boundingRect(cv2.findNonZero((gris > 0).astype("uint8")))
            return Image.fromarray(cv2.cvtColor(pano[y:y + h, x:x + w], cv2.COLOR_BGR2RGB))
        journal.warning("assemblage (mode %s) refusé, code %s", mode, code)
    return None


def _jpeg64(img: Image.Image, largeur: int, qualite=80) -> str:
    img = img.copy()
    img.thumbnail((largeur, largeur))
    t = io.BytesIO()
    img.save(t, "JPEG", quality=qualite, optimize=True)
    return base64.b64encode(t.getvalue()).decode()


class Balayage:
    """Une séquence à la fois, dans un fil à part ; le site suit son avancement (etat())."""

    def __init__(self, camera, servos, analyser, reglages: dict, assembleur=assembler, attendre=time.sleep):
        self.camera, self.servos, self.analyser = camera, servos, analyser
        self.reglages = reglages
        self.assembleur, self.attendre = assembleur, attendre
        self.verrou = threading.Lock()
        self.courant = None              # dictionnaire d'état de la dernière séquence

    def etat(self) -> dict:
        with self.verrou:
            return dict(self.courant) if self.courant else {"etat": "aucune", "reglages": self.reglages}

    def lancer(self, demande: dict) -> dict:
        r = valider(demande, self.reglages)
        with self.verrou:
            if self.courant and self.courant["etat"] == "en_cours":
                raise RuntimeError("une séquence est déjà en cours")
            pts = positions(r)
            self.courant = {"id": uuid.uuid4().hex[:8], "etat": "en_cours", "etape": "départ",
                            "fait": 0, "total": len(pts), "reglages": r, "debut": time.time(),
                            "erreur": None, "resultat": None}
            ident = self.courant["id"]
        threading.Thread(target=self._executer, args=(ident, r, pts), daemon=True, name="balayage").start()
        return self.etat()

    def _maj(self, **k):
        with self.verrou:
            self.courant.update(k)

    def _executer(self, ident, r, pts):
        dossier = tempfile.mkdtemp(prefix="hreth_balayage_")
        try:
            images, ordre = [], []
            for n, (pan, tilt) in enumerate(pts, 1):
                self._maj(etape=f"photo {n}/{len(pts)} (pan {pan}°, tilt {tilt}°)")
                self.servos.viser(pan, tilt)
                self.attendre(r["attente_s"])                    # laisser la caméra se stabiliser
                chemin = os.path.join(dossier, f"photo_{n:02d}.jpg")
                self.camera.photo(chemin)
                img = Image.open(chemin).convert("RGB")
                if img.width > LARGEUR_ASSEMBLAGE:
                    img = img.resize((LARGEUR_ASSEMBLAGE, round(img.height * LARGEUR_ASSEMBLAGE / img.width)))
                images.append(img)
                i = (n - 1) // r["colonnes"]
                j = (n - 1) % r["colonnes"] if i % 2 == 0 else r["colonnes"] - 1 - (n - 1) % r["colonnes"]
                ordre.append(i * r["colonnes"] + j)
                self._maj(fait=n)
            self._maj(etape="retour à la position de départ")
            try:
                self.servos.viser(r["pan"], r["tilt"])
            except Exception as e:                                # le retour raté n'annule pas les photos
                journal.warning("retour au départ : %s", e)

            self._maj(etape=f"assemblage de {len(images)} photos")
            pano = self.assembleur(images)
            methode = "assemblage" if pano is not None else "mosaïque"
            if pano is None:
                pano = mosaique(images, r["colonnes"], r["lignes"], ordre)
            chemin_pano = os.path.join(dossier, "assemblage.jpg")
            pano.save(chemin_pano, "JPEG", quality=92)

            self._maj(etape="analyse de l'image assemblée")
            # Cases de 112 px sur des photos réduites de moitié = 224 px sur la photo pleine résolution
            taille = max(32, round(224 * images[0].width / 3280))
            res = self.analyser(chemin_pano, r["envoyer"], "balayage", taille)
            res.update(assemblage_jpeg=_jpeg64(pano, LARGEUR_APERCU), methode=methode,
                       photos=len(images), taille_assemblage=list(pano.size),
                       duree_s=round(time.time() - self.courant["debut"]))
            self._maj(etat="terminee", etape="terminée", resultat=res)
            journal.info("séquence %s terminée : %d photos, %s, %s", ident, len(images), methode,
                         res.get("releve", {}).get("resume", {}).get("niveau"))
        except Exception as e:
            journal.exception("séquence %s", ident)
            self._maj(etat="echec", erreur=str(e))
        finally:
            shutil.rmtree(dossier, ignore_errors=True)
