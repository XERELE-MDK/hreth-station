"""Décision terrain : ressemblance, saine / incertaine / malade, nom de maladie, repli sur l'origine."""
import os

import numpy as np
import pytest

import tete_terrain as tt

CLASSES = np.array(["alternariose", "mildiou"])


def fausse_tete(chemin, w_bin, b_bin=0.0, W_mal=None, ref=None, seuil_nom=0.5):
    n = 4
    ref = np.eye(n, dtype=np.float16)[:2] if ref is None else ref
    W_mal = np.zeros((2, n), np.float32) if W_mal is None else W_mal
    np.savez(chemin, w_bin=np.asarray(w_bin, np.float32), b_bin=np.float32(b_bin), W_mal=W_mal,
             b_mal=np.zeros(2, np.float32), classes_mal=CLASSES, ref=ref,
             seuil_sain=np.float32(0.4), seuil_malade=np.float32(0.6), seuil_similarite=np.float32(0.77),
             seuil_vegetal=np.float32(0.2), seuil_nom=np.float32(seuil_nom))
    return str(chemin)


def vecteur(*v):
    return tt.Tete.normaliser(np.square(np.asarray(v, np.float32)))     # normaliser applique une racine


def test_non_reconnu_si_trop_different(tmp_path):
    t = tt.Tete(fausse_tete(tmp_path / "t.npz", [0, 0, 0, 0]))
    r = t.decider(vecteur(0, 0, 1, 0))                                     # orthogonal aux références
    assert r["statut"] == "non_reconnu" and r["p_maladie"] is None and r["similarite"] == 0.0
    t2 = tt.Tete(fausse_tete(tmp_path / "t2.npz", [0, 0, 0, 0]), seuil_similarite=-1)
    assert t2.decider(vecteur(0, 0, 1, 0))["statut"] != "non_reconnu"   # seuil réglable


@pytest.mark.parametrize("b, statut, classe", [(-3, "sain", "sain"), (0, "incertain", "indetermine"),
                                               (3, "maladie", "maladie_a_confirmer")])
def test_sain_incertain_malade(tmp_path, b, statut, classe):
    t = tt.Tete(fausse_tete(tmp_path / "t.npz", [0, 0, 0, 0], b_bin=b, seuil_nom=0.6))   # 2 classes à 50 %
    r = t.decider(vecteur(1, 0, 0, 0))
    assert (r["statut"], r["classe"]) == (statut, classe)
    assert 0 <= r["confiance"] <= 1 and r["decision"] == "terrain"


def test_nom_de_maladie_si_assez_sur(tmp_path):
    W = np.array([[5, 0, 0, 0], [0, 0, 0, 0]], np.float32)               # alternariose très probable
    t = tt.Tete(fausse_tete(tmp_path / "t.npz", [0, 0, 0, 0], b_bin=3, W_mal=W))
    r = t.decider(vecteur(1, 0, 0, 0))
    assert r["classe"] == "alternariose" and r["nom"].startswith("Alternariose")
    assert r["confiance_maladie"] > 0.9 and set(r["probas"]) == {"alternariose", "mildiou"}


class FauxInterpreteur:
    """Une sortie à 4 classes et une couche global_average_pooling (2048 réduite à 4 ici)."""

    def __init__(self, sortie, gap, avec_gap=True):
        self.sortie, self.gap, self.avec_gap = np.asarray(sortie, np.float32), np.asarray(gap, np.float32), avec_gap

    def allocate_tensors(self):
        pass

    def get_input_details(self):
        return [{"index": 0}]

    def get_output_details(self):
        return [{"index": 1}]

    def get_tensor_details(self):
        return [{"index": 2, "name": "model/global_average_pooling2d/Mean", "shape": (1, 2048)}] if self.avec_gap else []

    def set_tensor(self, i, x):
        pass

    def invoke(self):
        pass

    def get_tensor(self, i):
        return self.sortie[None] if i == 1 else self.gap[None]


@pytest.fixture
def etiquettes(tmp_path):
    p = tmp_path / "labels.txt"
    p.write_text("Tomato_Bacterial_spot\nTomato_Early_blight\nTomato__Tomato_YellowLeaf__Curl_Virus\nTomato_healthy\n")
    return str(p)


def test_decideur_terrain_et_version(tmp_path, etiquettes):
    tete = fausse_tete(tmp_path / "t.npz", [0, 0, 0, 0], b_bin=-3)
    d = tt.Decideur("m/tomato_resnet50_v1.tflite", etiquettes, tete,
                    interpreteur=FauxInterpreteur([0, 0.99, 0, 0.01], [1, 0, 0, 0]))
    assert d.decision == "terrain" and d.version == "tomato_resnet50_v1+tete_terrain"
    assert d.analyser(np.zeros((1, 224, 224, 3), np.float32))["statut"] == "sain"   # pas « alternariose »


def test_decideur_origine_et_replis(tmp_path, etiquettes):
    x = np.zeros((1, 224, 224, 3), np.float32)
    faux = lambda **k: FauxInterpreteur([0, 0.99, 0, 0.01], [1, 0, 0, 0], **k)
    d = tt.Decideur("tomato_resnet50_v1.tflite", etiquettes, decision="origine", interpreteur=faux())
    r = d.analyser(x)
    assert (d.decision, r["statut"], r["classe"], r["p_maladie"]) == ("origine", "maladie", "Tomato_Early_blight", 0.99)
    # tête absente ou couche introuvable : retour à l'origine, sans planter
    assert tt.Decideur("m.tflite", etiquettes, str(tmp_path / "absente.npz"), interpreteur=faux()).decision == "origine"
    tete = fausse_tete(tmp_path / "t.npz", [0, 0, 0, 0])
    assert tt.Decideur("m.tflite", etiquettes, tete, interpreteur=faux(avec_gap=False)).decision == "origine"


def test_vraie_tete_du_depot():
    """Le fichier livré se charge sans pickle et a la forme attendue."""
    t = tt.Tete(tt.TETE)
    assert t.ref.shape == (744, 2048) and t.w_bin.shape == (2048,) and len(t.classes) == 7
    assert set(t.classes) <= set(tt.NOMS_TERRAIN)
