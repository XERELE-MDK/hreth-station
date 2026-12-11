"""Usage : python3 build_head.py   (apres features.py ; necessite scikit-learn, a lancer sur un PC)
Entraine les deux 'tetes' terrain (sain/malade, puis nom de maladie) sur les vecteurs PlantDoc
et les enregistre en numpy pur (le Raspberry Pi n'a pas besoin de scikit-learn)."""
import numpy as np
from sklearn.linear_model import LogisticRegression
d = np.load("feats.npz"); F, Y, A = d["F"], d["Y"], d["A"]
def prep(X):
    X = np.sqrt(np.maximum(X, 0)); return X / (np.linalg.norm(X, axis=1, keepdims=True) + 1e-8)
X = prep(F); yb = (Y != "sain").astype(int)
mb = LogisticRegression(C=1, class_weight="balanced", max_iter=5000).fit(X, yb)
mal = Y != "sain"
mm = LogisticRegression(C=1, class_weight="balanced", max_iter=5000).fit(X[mal], Y[mal])
np.savez_compressed("tete_terrain.npz",
    w_bin=mb.coef_[0].astype(np.float32), b_bin=np.float32(mb.intercept_[0]),
    W_mal=mm.coef_.astype(np.float32), b_mal=mm.intercept_.astype(np.float32), classes_mal=mm.classes_,
    ref=X[A == 0].astype(np.float16),
    seuil_sain=np.float32(0.40), seuil_malade=np.float32(0.60), seuil_similarite=np.float32(0.77),
    seuil_vegetal=np.float32(0.20), seuil_nom=np.float32(0.50))
print("classes maladie:", list(mm.classes_))
import os; print("taille", os.path.getsize("tete_terrain.npz")//1024, "Ko")
