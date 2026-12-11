"""Agent de pilotage (hreth_agent.py) avec une fausse caméra, et capteur DHT22 (materiel/climat.py)."""
import io
import json
import threading
import time
import urllib.error
import urllib.request

import numpy as np
import pytest
from PIL import Image

import hreth_agent
from conftest import FauxESP32, FauxGSM, image_parcelle
from materiel import climat

SECRET = "secret-de-test-tres-long-0123456789"


class FausseCamera:
    """Remplace CameraPi : une feuille verte au centre sur un fond brun."""

    def __init__(self):
        self.ferme = False

    def image(self):
        a = np.ones((480, 640, 3), np.float32) * (120, 90, 60)
        a[90:390, 170:470] = (60, 140, 50)                                 # la « feuille » au centre
        a += np.random.default_rng(0).normal(0, 22, a.shape)              # grain, comme une vraie photo
        return Image.fromarray(np.clip(a, 0, 255).astype("uint8"))

    def photo(self, chemin):
        image_parcelle(chemin, (60, 135, 45))
        return chemin

    def fermer(self):
        self.ferme = True


@pytest.fixture
def agent(config, tmp_path):
    config["agent"]["secret"] = SECRET
    config["agent"]["autorises"] = "127.0.0.1"
    dossier = config["stockage"]["dossier"]
    camera = hreth_agent.GestionCamera(dossier, fabrique=FausseCamera, images_par_seconde=10)
    serveur = hreth_agent.creer_serveur(config, camera=camera, hote="127.0.0.1", port=0)
    fil = threading.Thread(target=serveur.serve_forever, daemon=True)
    fil.start()
    yield f"http://127.0.0.1:{serveur.server_address[1]}", camera
    serveur.shutdown()
    camera._fermer()


def appeler(base, methode, chemin, corps=b"", secret=SECRET, decalage=0, signature=None):
    ts = str(int(time.time()) + decalage)
    req = urllib.request.Request(base + chemin, data=corps if methode == "POST" else None, method=methode)
    req.add_header("X-HRETH-Horodatage", ts)
    req.add_header("X-HRETH-Signature", signature or hreth_agent.signature(secret, methode, chemin, ts, corps))
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", ""), e.read()


def jpeg(couleur=(60, 140, 50), taille=(640, 480)):
    a = np.ones((taille[1], taille[0], 3), np.float32) * couleur
    a += np.random.default_rng(1).normal(0, 22, a.shape)
    t = io.BytesIO()
    Image.fromarray(np.clip(a, 0, 255).astype("uint8")).save(t, "JPEG")
    return t.getvalue()


# ------------------------------------------------------------------ sécurité
def test_signature_obligatoire(agent):
    base, _ = agent
    assert appeler(base, "GET", "/etat", signature="0" * 64)[0] == 401
    assert appeler(base, "GET", "/etat", secret="mauvais-secret")[0] == 401
    assert appeler(base, "GET", "/etat", decalage=-120)[0] == 401          # requête rejouée trop tard


def test_signature_couvre_le_chemin_et_le_corps(agent):
    base, _ = agent
    ts = str(int(time.time()))
    sig_etat = hreth_agent.signature(SECRET, "GET", "/etat", ts, b"")
    req = urllib.request.Request(base + "/actions", method="GET")
    req.add_header("X-HRETH-Horodatage", ts)
    req.add_header("X-HRETH-Signature", sig_etat)                          # signature d'une autre route
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=10)
    assert e.value.code == 401


def test_adresse_non_autorisee(config, tmp_path):
    config["agent"]["secret"] = SECRET
    config["agent"]["autorises"] = "10.42.0.1"                            # pas 127.0.0.1
    serveur = hreth_agent.creer_serveur(config, camera=hreth_agent.GestionCamera(str(tmp_path), FausseCamera),
                                        hote="127.0.0.1", port=0)
    threading.Thread(target=serveur.serve_forever, daemon=True).start()
    try:
        assert appeler(f"http://127.0.0.1:{serveur.server_address[1]}", "GET", "/etat")[0] == 403
    finally:
        serveur.shutdown()


# ------------------------------------------------------------------ caméra et analyse
def test_etat_et_instantane(agent):
    base, camera = agent
    code, _, corps = appeler(base, "GET", "/etat")
    assert code == 200 and json.loads(corps)["station"] == "HRETH-TEST"
    code, type_, corps = appeler(base, "GET", "/instantane")
    assert code == 200 and type_ == "image/jpeg" and Image.open(io.BytesIO(corps)).size == (640, 480)
    code, _, corps = appeler(base, "GET", "/instantane?qualite=basse")
    assert Image.open(io.BytesIO(corps)).size == (320, 240)


def test_flux_mjpeg(agent):
    base, _ = agent
    code, type_, corps = appeler(base, "GET", "/flux?duree=1")
    assert code == 200 and type_.startswith("multipart/x-mixed-replace")
    assert corps.count(b"--hrethimage") >= 3                                # plusieurs images en 1 s


def test_analyse_du_carre_central(agent):
    base, _ = agent
    code, _, corps = appeler(base, "GET", "/analyse")
    r = json.loads(corps)
    assert code == 200 and r["feuille"] is True
    assert r["statut"] in ("sain", "maladie", "incertain", "non_reconnu")
    assert r["confiance"] is None if r["statut"] == "non_reconnu" else 0 <= r["confiance"] <= 1
    assert 0 < r["cadre"]["largeur"] < 1


def test_cycle_prioritaire_libere_la_camera(agent):
    base, camera = agent
    appeler(base, "GET", "/instantane")
    assert camera.cam is not None
    open(camera.demande_cycle, "w").close()                                 # le cycle réclame la caméra
    fin = time.monotonic() + 3
    while camera.cam is not None and time.monotonic() < fin:
        time.sleep(0.05)
    assert camera.cam is None
    assert appeler(base, "GET", "/instantane")[0] == 409                   # refus tant que le cycle tourne


def test_image_envoyee_feuille_et_parcelle(agent):
    base, _ = agent
    code, _, corps = appeler(base, "POST", "/image?mode=feuille", jpeg())
    assert code == 200 and json.loads(corps)["feuille"] is True
    code, _, corps = appeler(base, "POST", "/image?mode=parcelle", jpeg(taille=(1120, 896)))
    r = json.loads(corps)
    assert code == 200 and r["releve"]["grille"]["colonnes"] == 5 and r["carte_jpeg"] and r["envoi"] is None
    assert appeler(base, "POST", "/image", b"pas une image")[0] == 400


def test_photo_sans_envoi_ne_touche_pas_l_historique(agent, config):
    base, _ = agent
    code, _, corps = appeler(base, "POST", "/photo?envoyer=0")
    assert code == 200 and json.loads(corps)["carte_jpeg"]
    import os
    assert not os.path.exists(os.path.join(config["stockage"]["dossier"], "parcelle.db"))


# ------------------------------------------------------------------ actions
def test_liste_et_actions(agent):
    base, _ = agent
    actions = {a["nom"]: a for a in json.loads(appeler(base, "GET", "/actions")[2])}
    assert actions["redemarrer"]["confirmation"] is True and actions["etat_pi"]["confirmation"] is False
    r = json.loads(appeler(base, "POST", "/actions/file_envoi")[2])
    assert r["ok"] is True and "en_attente" in r["sortie"]
    assert appeler(base, "POST", "/actions/rm_rf")[0] == 404                     # hors de la liste
    assert appeler(base, "POST", "/actions/redemarrer")[0] == 409                # confirmation exigée


def test_une_action_en_echec_repond_proprement(agent):
    base, _ = agent
    r = json.loads(appeler(base, "POST", "/actions/climat")[2])                  # pas de DHT22 sur le PC
    assert r["ok"] is False and "DHT" in r["sortie"]


# ------------------------------------------------------------------ capteur DHT22 (pilote du noyau)
def faux_capteur(tmp_path, t="23500", h="61200", nom="dht11@4"):
    d = tmp_path / "iio:device0"
    d.mkdir()
    (d / "name").write_text(nom + "\n")
    (d / "in_temp_input").write_text(t)
    (d / "in_humidityrelative_input").write_text(h)
    return tmp_path


def test_lecture_dht(tmp_path):
    assert climat.lire_dht(faux_capteur(tmp_path)) == {"temperature_c": 23.5, "humidite_pct": 61.2}


def test_dht_absent_ou_valeur_absurde(tmp_path):
    with pytest.raises(climat.ErreurCapteur, match="dtoverlay"):
        climat.lire_dht(tmp_path)
    with pytest.raises(climat.ErreurCapteur, match="hors limites"):
        climat.lire_dht(faux_capteur(tmp_path, h="150000"), essais=1)


def test_cycle_utilise_le_dht_si_pas_d_esp32(config, parcelle_verte):
    import hreth_cycle
    config["climat"]["source"] = "gpio"
    bilan = hreth_cycle.executer_cycle(config, esp=None, gsm=FauxGSM(), image=parcelle_verte, sonner=lambda: True,
                                       termine_fil=lambda: None, eteindre=False,
                                       lire_climat_gpio=lambda: {"temperature_c": 27.0, "humidite_pct": 81.0})
    assert bilan["climat"] == {"temperature_c": 27.0, "humidite_pct": 81.0}
    assert bilan["erreurs"] == []


def test_climat_en_direct_avec_cache(config):
    config["agent"]["secret"] = SECRET
    config["agent"]["autorises"] = "127.0.0.1"
    lectures = []

    def lire():
        lectures.append(1)
        return {"temperature_c": 28.3, "humidite_pct": 30.5}
    serveur = hreth_agent.creer_serveur(config, camera=hreth_agent.GestionCamera(config["stockage"]["dossier"], FausseCamera),
                                        hote="127.0.0.1", port=0, climat=hreth_agent.Climat(lire))
    threading.Thread(target=serveur.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{serveur.server_address[1]}"
    try:
        r1 = json.loads(appeler(base, "GET", "/climat")[2])
        r2 = json.loads(appeler(base, "GET", "/climat")[2])
        assert (r1["temperature_c"], r1["humidite_pct"], r1["source"]) == (28.3, 30.5, "DHT22 (GPIO4)")
        assert r2 == r1 and len(lectures) == 1                    # 2e appel servi par le cache
    finally:
        serveur.shutdown()


def test_climat_capteur_absent(agent):
    base, _ = agent
    code, _, corps = appeler(base, "GET", "/climat")               # pas de DHT22 sur le PC
    assert code == 409 and "DHT" in json.loads(corps)["erreur"]


def test_petite_image_en_mode_parcelle(agent):
    """Une image d'internet de 275 x 183 (plus petite qu'une case de 224 px) : il faut un résultat, pas une
    connexion coupée."""
    base, _ = agent
    code, _, corps = appeler(base, "POST", "/image?mode=parcelle", jpeg(taille=(275, 183)))
    r = json.loads(corps)
    assert code == 200, r
    g = r["releve"]["grille"]
    assert g["lignes"] >= 3 and g["colonnes"] >= 3 and g["taille_case_px"] < 224


def test_image_minuscule_refusee_proprement(agent):
    base, _ = agent
    code, _, corps = appeler(base, "POST", "/image?mode=parcelle", jpeg(taille=(40, 30)))
    assert code == 400 and "petite" in json.loads(corps)["erreur"]


# ------------------------------------------------------------------ servomoteurs
@pytest.fixture
def agent_servos(config):
    config["agent"]["secret"] = SECRET
    config["agent"]["autorises"] = "127.0.0.1"
    config["cycle"]["positions"] = "pos0:90:60, pos1:30:100"
    esp = FauxESP32()
    servos = hreth_agent.Servos(config, ouvrir=lambda: esp, reveiller=lambda: esp.appels.append(("réveil",)),
                                attente_reveil_s=0)
    serveur = hreth_agent.creer_serveur(config, camera=hreth_agent.GestionCamera(config["stockage"]["dossier"], FausseCamera),
                                        hote="127.0.0.1", port=0, servos=servos)
    threading.Thread(target=serveur.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{serveur.server_address[1]}", esp, servos
    serveur.shutdown()


def test_servo_position_inconnue_puis_mouvement(agent_servos):
    base, esp, _ = agent_servos
    e = json.loads(appeler(base, "GET", "/servo")[2])
    assert e["connue"] is False and e["limites"]["tilt_min"] == 20
    assert [p["nom"] for p in e["positions"]] == ["pos0", "pos1"]
    statut, _, r = appeler(base, "POST", "/servo", json.dumps({"pan": 120, "tilt": 70}).encode())
    assert statut == 200 and (json.loads(r)["pan"], json.loads(r)["tilt"]) == (120, 70)
    assert json.loads(appeler(base, "GET", "/servo")[2])["connue"] is True
    assert esp.appels[-1] == ("servo", 120, 70)


def test_servo_borne_aux_limites_et_position_nommee(agent_servos):
    base, esp, _ = agent_servos
    r = json.loads(appeler(base, "POST", "/servo", json.dumps({"pan": 250, "tilt": 0}).encode())[2])
    assert (r["pan"], r["tilt"]) == (180, 20) and esp.appels[-1] == ("servo", 180, 20)
    r = json.loads(appeler(base, "POST", "/servo", json.dumps({"position": "pos1"}).encode())[2])
    assert (r["pan"], r["tilt"]) == (30, 100)


@pytest.mark.parametrize("corps", [b"pas du json", b'{"pan": "90", "tilt": 60}', b'{"pan": 90}', b'{"pan": true, "tilt": 60}',
                                   b'{"position": "pos9"}'])
def test_servo_demande_invalide(agent_servos, corps):
    base, esp, _ = agent_servos
    assert appeler(base, "POST", "/servo", corps)[0] == 400
    assert esp.appels == []


def test_servo_esp32_absent_ou_muet(agent_servos):
    base, esp, servos = agent_servos
    esp.en_panne = True
    statut, _, r = appeler(base, "POST", "/servo", json.dumps({"pan": 90, "tilt": 60}).encode())
    assert statut == 409 and "ne répond pas" in json.loads(r)["erreur"]

    def sans_port():
        raise OSError("/dev/serial0 introuvable")
    servos.ouvrir = sans_port
    statut, _, r = appeler(base, "POST", "/servo", json.dumps({"pan": 90, "tilt": 60}).encode())
    assert statut == 409 and "injoignable" in json.loads(r)["erreur"]
    assert servos.etat()["connue"] is False


def test_servo_un_seul_mouvement_a_la_fois(agent_servos):
    base, _, servos = agent_servos
    servos.verrou.acquire()
    try:
        statut, _, r = appeler(base, "POST", "/servo", json.dumps({"pan": 90, "tilt": 60}).encode())
        assert statut == 409 and "déjà en cours" in json.loads(r)["erreur"]
    finally:
        servos.verrou.release()


def test_bouton_viser_passe_par_les_servos(agent_servos):
    base, esp, servos = agent_servos
    r = json.loads(appeler(base, "POST", "/actions/viser_pos0")[2])
    assert r["ok"] is True and esp.appels[-1] == ("servo", 90, 60) and servos.etat()["pan"] == 90


def test_servo_reveille_l_esp32_endormi_puis_reessaie(agent_servos):
    base, esp, _ = agent_servos
    reponses = iter([RuntimeError("pas de réponse"), None])
    servo_normal = esp.servo

    def servo(pan, tilt):
        e = next(reponses)
        if e:
            esp.appels.append(("muet",))
            raise e
        return servo_normal(pan, tilt)
    esp.servo = servo
    statut, _, r = appeler(base, "POST", "/servo", json.dumps({"pan": 100, "tilt": 70}).encode())
    assert statut == 200 and json.loads(r)["pan"] == 100
    assert esp.appels == [("muet",), ("réveil",), ("servo", 100, 70)]


def test_servo_occupe_par_le_cycle_sans_reveil(agent_servos):
    from materiel.esp32 import ESP32Occupe
    base, esp, servos = agent_servos

    def occupe():
        raise ESP32Occupe("liaison avec l'ESP32 déjà utilisée (cycle automatique en cours ?)")
    servos.ouvrir = occupe
    statut, _, r = appeler(base, "POST", "/servo", json.dumps({"pan": 90, "tilt": 60}).encode())
    assert statut == 409 and "cycle automatique" in json.loads(r)["erreur"]
    assert esp.appels == []                                   # pas d'impulsion de réveil


def test_position_lue_sur_l_esp32(agent_servos):
    base, esp, _ = agent_servos
    esp.bonjour = lambda: {"ok": True, "version": "1.1", "pan": 75, "tilt": 95}
    e = json.loads(appeler(base, "GET", "/servo")[2])
    assert (e["pan"], e["tilt"], e["connue"]) == (75, 95, True)


def test_maintenance_tant_que_le_site_est_ouvert(agent_servos):
    base, esp, servos = agent_servos
    ctx = {"servos": servos}
    arret = threading.Event()
    fil = threading.Thread(target=hreth_agent.entretien, args=(ctx, 0.05, 0.3, arret), daemon=True)
    fil.start()
    time.sleep(0.2)
    assert ("maintenance",) not in esp.appels                 # personne sur le site : rien
    ctx["activite"] = time.monotonic()
    time.sleep(0.2)
    assert ("maintenance",) in esp.appels
    time.sleep(0.5)                                           # plus d'activité depuis > 0,3 s
    m = esp.appels.count(("maintenance",))
    time.sleep(0.3)
    assert esp.appels.count(("maintenance",)) == m
    arret.set()


def test_verrou_entre_cycle_et_agent(tmp_path, monkeypatch):
    from materiel import esp32
    monkeypatch.setattr(esp32, "VERROU", str(tmp_path / "verrou"))
    premier = esp32._prendre_verrou(0)
    with pytest.raises(esp32.ESP32Occupe):
        esp32._prendre_verrou(0.2)
    import fcntl
    fcntl.flock(premier, fcntl.LOCK_UN)
    premier.close()
    esp32._prendre_verrou(0).close()
