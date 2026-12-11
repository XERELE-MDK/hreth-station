"""Séquence d'analyse : grille en serpentin, photos, assemblage (ou mosaïque), analyse, retour au départ."""
import json
import threading
import time

import pytest
from PIL import Image

import hreth_agent
import hreth_balayage as hb
from test_agent import SECRET, FausseCamera, appeler

REGLAGES = {"pan": 60, "tilt": 50, "colonnes": 3, "lignes": 2, "pas_pan": 20, "pas_tilt": 20, "attente_s": 0}


def test_positions_en_serpentin():
    assert hb.positions(REGLAGES) == [(60, 50), (80, 50), (100, 50), (100, 70), (80, 70), (60, 70)]


@pytest.mark.parametrize("demande, message", [
    ({"colonnes": 9}, "grille"), ({"colonnes": 1, "lignes": 1}, "au moins 2"),
    ({"pas_pan": 0}, "pas"), ({"pan": "60"}, "entier"), ({"lignes": True}, "entier"), ({"tilt": 200}, "départ"),
])
def test_demandes_refusees(demande, message):
    with pytest.raises(ValueError, match=message):
        hb.valider(demande, REGLAGES)


def test_mosaique_respecte_la_grille():
    couleurs = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)]
    imgs = [Image.new("RGB", (10, 8), c) for c in couleurs]
    # serpentin 2×2 : photos 0,1 sur la ligne 0 ; photo 2 en (1,1), photo 3 en (1,0)
    m = hb.mosaique(imgs, 2, 2, [0, 1, 3, 2])
    assert m.size == (20, 16)
    assert m.getpixel((5, 4)) == couleurs[0] and m.getpixel((15, 4)) == couleurs[1]
    assert m.getpixel((15, 12)) == couleurs[2] and m.getpixel((5, 12)) == couleurs[3]


class FauxServos:
    def __init__(self):
        self.vises = []

    def viser(self, pan, tilt):
        self.vises.append((pan, tilt))


def attendre_fin(b, delai=20):
    fin = time.monotonic() + delai
    while b.etat()["etat"] == "en_cours" and time.monotonic() < fin:
        time.sleep(0.05)
    return b.etat()


def test_sequence_complete_avec_mosaique(config):
    servos, analyses = FauxServos(), []

    def analyser(chemin, envoyer, position, taille):
        analyses.append((Image.open(chemin).size, envoyer, position, taille))
        return {"releve": {"resume": {"niveau": "vert"}}, "carte_jpeg": "", "envoi": None}

    cam = hreth_agent.GestionCamera(config["stockage"]["dossier"], FausseCamera)
    b = hb.Balayage(cam, servos, analyser, REGLAGES, assembleur=lambda imgs: None, attendre=lambda s: None)
    e = b.lancer({"colonnes": 2, "lignes": 2, "envoyer": True})
    assert e["etat"] == "en_cours" and e["total"] == 4
    e = attendre_fin(b)
    assert e["etat"] == "terminee", e
    assert servos.vises == [(60, 50), (80, 50), (80, 70), (60, 70), (60, 50)]    # puis retour au départ
    r = e["resultat"]
    assert r["methode"] == "mosaïque" and r["photos"] == 4 and r["assemblage_jpeg"]
    (taille_img, envoyer, position, taille), = analyses
    l, h = taille_img[0] // 2, taille_img[1] // 2                          # mosaïque 2×2 des photos
    assert envoyer is True and position == "balayage"
    assert taille == max(32, round(224 * l / 3280))                        # 224 px à pleine résolution


def test_taille_des_cases_sur_photos_reduites():
    assert max(32, round(224 * hb.LARGEUR_ASSEMBLAGE / 3280)) == 112


def test_une_seule_sequence_a_la_fois_et_echec_servo(config):
    class ServosLents(FauxServos):
        def viser(self, pan, tilt):
            time.sleep(0.2)
            raise hreth_agent.ServoIndisponible("ESP32 injoignable : test")

    cam = hreth_agent.GestionCamera(config["stockage"]["dossier"], FausseCamera)
    b = hb.Balayage(cam, ServosLents(), lambda *a: {}, REGLAGES, attendre=lambda s: None)
    b.lancer({})
    with pytest.raises(RuntimeError, match="déjà en cours"):
        b.lancer({})
    e = attendre_fin(b)
    assert e["etat"] == "echec" and "ESP32 injoignable" in e["erreur"]


def test_routes_balayage(config):
    config["agent"]["secret"] = SECRET
    config["agent"]["autorises"] = "127.0.0.1"
    servos = FauxServos()
    cam = hreth_agent.GestionCamera(config["stockage"]["dossier"], FausseCamera)
    b = hb.Balayage(cam, servos, lambda *a: {"releve": {}, "carte_jpeg": "", "envoi": None}, REGLAGES,
                    assembleur=lambda imgs: None, attendre=lambda s: None)
    serveur = hreth_agent.creer_serveur(config, camera=cam, hote="127.0.0.1", port=0, servos=servos, balayage=b)
    threading.Thread(target=serveur.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{serveur.server_address[1]}"
    try:
        assert json.loads(appeler(base, "GET", "/balayage")[2])["etat"] == "aucune"
        assert appeler(base, "POST", "/balayage", b'{"colonnes": 9}')[0] == 400
        assert appeler(base, "POST", "/balayage", b"[1]")[0] == 400
        statut, _, r = appeler(base, "POST", "/balayage", b'{"colonnes": 2, "lignes": 1}')
        assert statut == 202 and json.loads(r)["total"] == 2
        assert attendre_fin(b)["etat"] == "terminee"
        assert json.loads(appeler(base, "GET", "/balayage")[2])["resultat"]["photos"] == 2
    finally:
        serveur.shutdown()


def test_camera_figee_relancee(config):
    """Le fil de capture meurt (caméra bloquée) : la prochaine demande relance la caméra au lieu de
    renvoyer indéfiniment la dernière image."""
    cam = hreth_agent.GestionCamera(config["stockage"]["dossier"], FausseCamera)
    cam.image()
    premiere = cam.cam
    with cam.verrou:                     # simule un fil de capture mort sans fermer la caméra
        cam.fil = threading.Thread(target=lambda: None)
        cam.fil.start()
        cam.fil.join()
        cam.dernier_t = 0
    img, jpeg = cam.image()
    assert cam.cam is not premiere and jpeg
