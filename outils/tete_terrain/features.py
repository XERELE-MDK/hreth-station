"""Extrait le vecteur de 2048 caracteristiques (global average pooling) du modele TFLite
pour chaque photo PlantDoc de tomate, avec 3 versions par photo (originale, miroir, centre 80 %)."""
import glob, os, sys
import numpy as np, cv2
from ai_edge_litert.interpreter import Interpreter

# usage : python3 features.py <dossier PlantDoc-Dataset> [modele.tflite]
PD = sys.argv[1] if len(sys.argv) > 1 else "PlantDoc-Dataset"
MODELE = sys.argv[2] if len(sys.argv) > 2 else "tomato_resnet50_v1.tflite"
it = Interpreter(model_path=MODELE, num_threads=2, experimental_preserve_all_tensors=True)
it.allocate_tensors()
I = it.get_input_details()[0]["index"]; O = it.get_output_details()[0]["index"]
GAP = [d["index"] for d in it.get_tensor_details() if "global_average_pooling" in d["name"] and tuple(d["shape"]) == (1, 2048)][0]

def run(x):
    it.set_tensor(I, x.astype(np.float32)[None]); it.invoke()
    return it.get_tensor(GAP)[0].copy(), it.get_tensor(O)[0].copy()

def square(img, frac=1.0):
    h, w = img.shape[:2]; c = int(min(h, w) * frac)
    y, x = (h - c) // 2, (w - c) // 2
    return cv2.resize(img[y:y + c, x:x + c], (224, 224), interpolation=cv2.INTER_AREA)

CLS = {"Tomato leaf": "sain", "Tomato Early blight leaf": "alternariose",
       "Tomato leaf bacterial spot": "tache_bacterienne", "Tomato leaf yellow virus": "tylcv",
       "Tomato Septoria leaf spot": "septoriose", "Tomato leaf late blight": "mildiou",
       "Tomato leaf mosaic virus": "mosaique", "Tomato mold leaf": "cladosporiose"}
F, P, Y, S, G, A = [], [], [], [], [], []
gid = 0
for split in ["train", "test"]:
    for d, c in CLS.items():
        for p in sorted(glob.glob(os.path.join(PD, split, d, "*"))):
            im = cv2.imread(p)
            if im is None: continue
            rgb = cv2.cvtColor(im, cv2.COLOR_BGR2RGB)
            for ai, x in enumerate([square(rgb), square(rgb)[:, ::-1], square(rgb, 0.8)]):
                f, pr = run(x)
                F.append(f); P.append(pr); Y.append(c); S.append(split); G.append(gid); A.append(ai)
            gid += 1
np.savez_compressed("feats.npz", F=np.array(F, np.float32), P=np.array(P, np.float32), Y=np.array(Y),
                    S=np.array(S), G=np.array(G), A=np.array(A))
print(gid, "photos", len(F), "vecteurs")
