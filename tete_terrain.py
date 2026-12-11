"""HRETH-TECH - décision « terrain » : le ResNet50 extrait, une tête apprise sur des photos de champ décide.

Le modèle d'origine (tomato_resnet50_v1.tflite, 4 classes) a été appris sur des photos de laboratoire
(Kaggle zunorain/tomato-dataset-v2). Sur de vraies photos, il répond presque toujours « alternariose »,
même pour une image unie grise (99 %). La « tête terrain » (tete_terrain.npz, outils/tete_terrain/)
garde ce modèle pour extraire 2 048 caractéristiques (couche global_average_pooling) et décide avec :

  1. un contrôle de ressemblance avec 744 photos de feuilles de tomate de champ (PlantDoc) :
     trop différente -> « non_reconnu » ;
  2. une régression logistique saine / malade : < 40 % sain, >= 60 % maladie, entre les deux incertain ;
  3. une seconde régression qui propose l'une des 7 maladies, affichée si sa confiance atteint 50 %.

Le contrôle de feuille de hreth_detect.verifier_feuille (nuit, flou, sol nu…) reste fait avant.
Réglage : [modele] decision = terrain (défaut) ou origine (ancien comportement) dans station.ini.

Données de la tête : PlantDoc (Singh et al., CoDS-COMAD 2020), licence CC BY 4.0.
"""
import logging
import os

import numpy as np

journal = logging.getLogger("hreth.decision")

ICI = os.path.dirname(os.path.abspath(__file__))
TETE = os.path.join(ICI, "tete_terrain.npz")
MODELE = os.path.join(ICI, "tomato_resnet50_v1.tflite")
ETIQUETTES = os.path.join(ICI, "labels.txt")

NOMS_TERRAIN = {
    "sain": "Plante saine",
    "indetermine": "Saine ou malade : à confirmer",
    "maladie_a_confirmer": "Maladie (type à confirmer)",
    "alternariose": "Alternariose (brûlure précoce)",
    "cladosporiose": "Cladosporiose (moisissure des feuilles)",
    "mildiou": "Mildiou (brûlure tardive)",
    "mosaique": "Virus de la mosaïque",
    "septoriose": "Septoriose",
    "tache_bacterienne": "Tache bactérienne",
    "tylcv": "Virus de l'enroulement jaune (TYLCV)",
}
NOMS_ORIGINE = {                                 # les 4 classes du modèle d'origine (labels.txt)
    "Tomato_Bacterial_spot": "Tache bactérienne",
    "Tomato_Early_blight": "Alternariose (brûlure précoce)",
    "Tomato__Tomato_YellowLeaf__Curl_Virus": "Virus de l'enroulement jaune (TYLCV)",
    "Tomato_healthy": "Feuille saine",
}
STATUTS = ("sain", "maladie", "incertain", "non_reconnu")


class Tete:
    """Les poids de tete_terrain.npz (numpy seul : pas de scikit-learn sur le Pi)."""

    def __init__(self, chemin=TETE, seuil_similarite=None):
        t = np.load(chemin, allow_pickle=False)
        self.w_bin, self.b_bin = t["w_bin"].astype(np.float32), float(t["b_bin"])
        self.W_mal, self.b_mal = t["W_mal"].astype(np.float32), t["b_mal"].astype(np.float32)
        self.classes = [str(c) for c in t["classes_mal"]]
        self.ref = t["ref"].astype(np.float32)
        self.seuil_sain, self.seuil_malade = float(t["seuil_sain"]), float(t["seuil_malade"])
        self.seuil_nom = float(t["seuil_nom"])
        self.seuil_similarite = float(t["seuil_similarite"]) if seuil_similarite is None else seuil_similarite

    @staticmethod
    def normaliser(gap: np.ndarray) -> np.ndarray:
        f = np.sqrt(np.maximum(np.asarray(gap, dtype=np.float32).ravel(), 0))
        return f / (np.linalg.norm(f) + 1e-8)

    def decider(self, f: np.ndarray) -> dict:
        """f : caractéristiques normalisées (2048). Même forme de résultat que la décision d'origine."""
        sim = float((self.ref @ f).max())
        r = {"decision": "terrain", "similarite": round(sim, 3), "p_maladie": None,
             "classe": None, "nom": None, "confiance": None, "probas": {}}
        if sim < self.seuil_similarite:
            return {**r, "statut": "non_reconnu", "raison": f"pas reconnue comme une feuille de tomate "
                                                            f"(ressemblance {sim:.2f} < {self.seuil_similarite:.2f})"}
        pm = float(1 / (1 + np.exp(-(f @ self.w_bin + self.b_bin))))
        r["p_maladie"] = round(pm, 3)
        if pm < self.seuil_sain:
            return {**r, "statut": "sain", "classe": "sain", "nom": NOMS_TERRAIN["sain"],
                    "confiance": round(1 - pm, 3), "raison": None}
        if pm < self.seuil_malade:
            return {**r, "statut": "incertain", "classe": "indetermine", "nom": NOMS_TERRAIN["indetermine"],
                    "confiance": round(max(pm, 1 - pm), 3),
                    "raison": f"probabilité de maladie {pm:.0%} : reprendre la photo plus près"}
        z = self.W_mal @ f + self.b_mal
        q = np.exp(z - z.max())
        q /= q.sum()
        k = int(np.argmax(q))
        probas = {c: round(float(v), 3) for c, v in zip(self.classes, q)}
        classe = self.classes[k] if q[k] >= self.seuil_nom else "maladie_a_confirmer"
        return {**r, "statut": "maladie", "classe": classe, "nom": NOMS_TERRAIN.get(classe, classe),
                "confiance": round(pm, 3), "confiance_maladie": round(float(q[k]), 3), "probas": probas,
                "raison": None}


class Decideur:
    """Un interpréteur LiteRT et la règle de décision. Pas thread-safe : protéger par un verrou."""

    def __init__(self, modele=MODELE, etiquettes=ETIQUETTES, tete=TETE, decision="terrain", threads=4,
                 seuil_origine=0.70, seuil_similarite=None, interpreteur=None):
        self.modele, self.seuil_origine = modele, seuil_origine
        self.noms = [l.strip() for l in open(etiquettes, encoding="utf-8") if l.strip()]
        self.tete = None
        if decision == "terrain":
            if os.path.exists(tete):
                self.tete = Tete(tete, seuil_similarite)
            else:
                journal.warning("%s absent : décision d'origine", tete)
        if interpreteur is None:
            from hreth_detect import Interpreter
            kw = {"experimental_preserve_all_tensors": True} if self.tete else {}
            try:
                interpreteur = Interpreter(model_path=modele, num_threads=threads, **kw)
            except TypeError:                       # LiteRT trop ancien pour lire les couches internes
                journal.warning("LiteRT trop ancien pour la tête terrain : décision d'origine")
                self.tete = None
                interpreteur = Interpreter(model_path=modele, num_threads=threads)
        self.it = interpreteur
        self.it.allocate_tensors()
        self.entree = self.it.get_input_details()[0]["index"]
        self.sortie = self.it.get_output_details()[0]["index"]
        self.gap = None
        if self.tete:
            gap = [t["index"] for t in self.it.get_tensor_details()
                   if "global_average_pooling" in t["name"] and tuple(t["shape"]) == (1, 2048)]
            if gap:
                self.gap = gap[0]
            else:
                journal.warning("couche global_average_pooling introuvable : décision d'origine")
                self.tete = None

    @property
    def decision(self) -> str:
        return "terrain" if self.tete else "origine"

    @property
    def version(self) -> str:
        base = os.path.splitext(os.path.basename(self.modele))[0]
        return f"{base}+tete_terrain" if self.tete else base

    def analyser(self, x: np.ndarray) -> dict:
        """x : tenseur (1, 224, 224, 3) de hreth_detect.vers_tenseur. Renvoie statut, classe, nom,
        confiance, p_maladie, probas (+ similarite en décision terrain)."""
        self.it.set_tensor(self.entree, x)
        self.it.invoke()
        if self.tete:
            return self.tete.decider(Tete.normaliser(self.it.get_tensor(self.gap)))
        p = self.it.get_tensor(self.sortie)[0]
        k = int(np.argmax(p))
        classe, conf = self.noms[k], float(p[k])
        sain = "Tomato_healthy"
        return {"decision": "origine", "classe": classe, "nom": NOMS_ORIGINE.get(classe, classe),
                "confiance": round(conf, 3),
                "p_maladie": round(1 - float(p[self.noms.index(sain)]), 3) if sain in self.noms else None,
                "probas": {n: round(float(v), 3) for n, v in zip(self.noms, p)},
                "statut": "incertain" if conf < self.seuil_origine else ("sain" if classe == sain else "maladie"),
                "raison": f"confiance < {self.seuil_origine}" if conf < self.seuil_origine else None}


def depuis_config(config=None, threads=4, **kw) -> Decideur:
    """Décideur réglé par [modele] de station.ini (decision, seuil_similarite)."""
    if config is None:
        import hreth_envoi
        config = hreth_envoi.lire_config()
    m = config["modele"] if "modele" in config else {}
    seuil = m.get("seuil_similarite", "").strip()
    return Decideur(decision=m.get("decision", "terrain").strip().lower(), threads=threads,
                    seuil_similarite=float(seuil) if seuil else None, **kw)
