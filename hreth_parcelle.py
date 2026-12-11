#!/usr/bin/env python3
"""HRETH-TECH - releve quotidien d'une parcelle vue d'en haut (camera a ~1 m du feuillage).

La photo est decoupee en cases. Chaque case recoit :
  niveau 1 (sans IA)  : part de vegetal, indice de vert, part jaunie, evolution depuis les
                        releves precedents (meme camera, meme cadrage) ;
  niveau 2 (modele)   : diagnostic du modele de feuille sur les cases pleines de vegetal
                        (a 1 m, une case de 224 px couvre ~8 cm, a peu pres une foliole) ;
puis un score de risque de 0 a 100. Sortie : un releve JSON, une carte de chaleur, et
une mise en file d'envoi (hreth_envoi.py).

Exemples :
  python3 hreth_parcelle.py                                  # photo avec la camera
  python3 hreth_parcelle.py --image parcelle.jpg             # tester sur une image
  python3 hreth_parcelle.py --temperature 27 --humidite 85 --envoyer

Les seuils et les poids du score sont PROVISOIRES : a regler avec l'agronome sur de vrais
releves (toutes les mesures sont dans le JSON).
"""
import argparse
import json
import math
import os
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timedelta

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from hreth_detect import (ICI, NOMS_FR, SEUIL_EXG, Interpreter, photographier, verifier_feuille,
                          vers_tenseur)

TAILLE_CASE = 224               # px de la photo pleine resolution ; a 1 m : ~8 cm de cote
PART_VEGETALE_CASE_MIN = 0.15   # en dessous : case de sol, ignoree
PART_VEGETALE_MODELE_MIN = 0.50 # au-dessus : la case est assez pleine pour le modele de feuille
RAPPORT_JAUNE = 0.85            # pixel vegetal « jauni » si rouge > 0,85 x vert
DEGRADATION_MAX = 0.15          # baisse d'indice de vert comptee comme degradation maximale
JAUNE_MAX = 0.50                # part jaunie comptee comme maximale
POIDS = {"modele": 0.5, "jaune": 0.2, "evolution": 0.2, "climat": 0.1}
LARGEUR_REDUITE = 1280          # photo envoyee au serveur (~150 Ko)

SCHEMA = """
CREATE TABLE IF NOT EXISTS releves (
    id TEXT PRIMARY KEY, horodatage TEXT NOT NULL, position TEXT,
    lignes INTEGER, colonnes INTEGER, taille_case INTEGER, largeur INTEGER, hauteur INTEGER
);
CREATE TABLE IF NOT EXISTS cases (
    releve_id TEXT NOT NULL, ligne INTEGER NOT NULL, colonne INTEGER NOT NULL,
    part_vegetale REAL, vert_moyen REAL, part_jaune REAL, p_maladie REAL,
    PRIMARY KEY (releve_id, ligne, colonne)
);
"""


# ---------------------------------------------------------------- niveau 1 : mesures sans IA
def grille(largeur, hauteur, taille):
    """Nombre de lignes et colonnes de cases entieres, et marge pour centrer la grille."""
    colonnes, lignes = largeur // taille, hauteur // taille
    return lignes, colonnes, (largeur - colonnes * taille) // 2, (hauteur - lignes * taille) // 2


def mesures_cases(img, lignes, colonnes, ox, oy, taille, reduction=4):
    """Mesures de chaque case, calculees d'un coup sur une image reduite (rapide sur le Pi).
    Renvoie trois tableaux (lignes x colonnes) : part_vegetale, vert_moyen, part_jaune."""
    s = max(8, taille // reduction)
    zone = img.crop((ox, oy, ox + colonnes * taille, oy + lignes * taille))
    a = np.asarray(zone.resize((colonnes * s, lignes * s), Image.BILINEAR), dtype=np.float32)
    a = a.reshape(lignes, s, colonnes, s, 3).transpose(0, 2, 1, 3, 4)    # (L, C, s, s, 3)
    gris = a.mean(axis=-1)
    exg = (2 * a[..., 1] - a[..., 0] - a[..., 2]) / (a.sum(axis=-1) + 1e-6)
    vegetal = (exg > SEUIL_EXG) & (gris > 25)                          # vert ou jaune
    jaune = vegetal & (a[..., 0] > RAPPORT_JAUNE * a[..., 1])
    n = vegetal.sum(axis=(2, 3))
    with np.errstate(invalid="ignore", divide="ignore"):
        vert = np.where(n > 0, (exg * vegetal).sum(axis=(2, 3)) / n, np.nan)
        part_jaune = np.where(n > 0, jaune.sum(axis=(2, 3)) / n, np.nan)
    return vegetal.mean(axis=(2, 3)), vert, part_jaune


def risque_climat(temperature, humidite, heures_humides=None):
    """Risque climatique 0-1 (PROVISOIRE, a valider par l'agronome) : les maladies fongiques
    et bacteriennes de la tomate aiment l'humidite elevee et la chaleur moderee.

    Avec l'historique de l'ESP32, on compte les heures d'humidite >= 90 % sur 24 h (surtout la
    nuit) : bien plus parlant qu'une seule mesure a 10:00, ou l'air est deja sec."""
    if heures_humides is not None:
        r = 1.0 if heures_humides >= 10 else 0.7 if heures_humides >= 6 else 0.4 if heures_humides >= 3 else 0.1
    elif humidite is None:
        return None
    else:
        r = 1.0 if humidite >= 90 else 0.7 if humidite >= 80 else 0.4 if humidite >= 70 else 0.1
    if temperature is not None and not 18 <= temperature <= 30:
        r *= 0.5
    return round(r, 2)


# ---------------------------------------------------------------- historique (evolution)
def ouvrir_historique(dossier):
    os.makedirs(dossier, exist_ok=True)
    base = sqlite3.connect(os.path.join(dossier, "parcelle.db"), timeout=10)
    base.row_factory = sqlite3.Row
    base.executescript(SCHEMA)
    return base


def releves_de_reference(base, quand, position, cle):
    """Le releve precedent et celui d'il y a environ 7 jours (entre 5 et 9 jours), pris avec
    la meme position et la meme grille. Renvoie {nom: {(ligne, colonne): vert_moyen}}."""
    lignes, colonnes, taille, largeur, hauteur = cle
    candidats = base.execute(
        "SELECT id, horodatage FROM releves WHERE position IS ? AND lignes = ? AND colonnes = ? "
        "AND taille_case = ? AND largeur = ? AND hauteur = ? AND horodatage < ? "
        "ORDER BY horodatage DESC", (position, lignes, colonnes, taille, largeur, hauteur,
                                     quand.isoformat())).fetchall()
    choix = {}
    if candidats:
        choix["precedent"] = candidats[0]
    semaine = [c for c in candidats
               if timedelta(days=5) <= quand - datetime.fromisoformat(c["horodatage"]) <= timedelta(days=9)]
    if semaine:
        choix["j7"] = min(semaine, key=lambda c: abs(
            (quand - datetime.fromisoformat(c["horodatage"])) - timedelta(days=7)))
    resultat = {}
    for nom, r in choix.items():
        resultat[nom] = {(c["ligne"], c["colonne"]): (c["vert_moyen"], c["part_vegetale"])
                         for c in base.execute("SELECT * FROM cases WHERE releve_id = ?", (r["id"],))}
        resultat[nom]["_horodatage"] = r["horodatage"]
    return resultat


# ---------------------------------------------------------------- score et carte
def score_case(p_maladie, part_jaune, degradation, climat):
    """Moyenne ponderee des indicateurs disponibles, ramenee sur 100.

    La degradation ne compte que si la case s'est AGGRAVEE : « pas pire qu'hier » n'est pas un
    signe de bonne sante, et ne doit pas faire baisser le score d'une zone qui reste jaunie."""
    composantes = {"modele": p_maladie,
                   "jaune": None if part_jaune is None else min(1.0, part_jaune / JAUNE_MAX),
                   "evolution": degradation if degradation else None, "climat": climat}
    dispo = {k: v for k, v in composantes.items() if v is not None}
    if not dispo:
        return None
    return round(100 * sum(POIDS[k] * v for k, v in dispo.items()) / sum(POIDS[k] for k in dispo))


def couleur(score):
    """0 vert -> 50 jaune -> 100 rouge."""
    t = max(0.0, min(1.0, score / 100))
    vert, jaune, rouge = (40, 180, 80), (240, 200, 40), (220, 40, 40)
    a, b, u = (vert, jaune, t * 2) if t < 0.5 else (jaune, rouge, (t - 0.5) * 2)
    return tuple(int(a[i] + (b[i] - a[i]) * u) for i in range(3))


def police(taille):
    try:
        return ImageFont.load_default(size=taille)       # Pillow >= 10.1
    except TypeError:
        return ImageFont.load_default()


def dessiner_carte(photo_reduite, cases, prioritaires, k, ox, oy, taille):
    """Carte de chaleur sur la photo reduite : couleur = score, cases de sol laissees nues,
    zones prioritaires encadrees et numerotees."""
    fond = photo_reduite.convert("RGBA")
    calque = Image.new("RGBA", fond.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(calque)
    rect = lambda c: (ox * k + c["colonne"] * taille * k, oy * k + c["ligne"] * taille * k,
                      ox * k + (c["colonne"] + 1) * taille * k - 1, oy * k + (c["ligne"] + 1) * taille * k - 1)
    for c in cases:
        if c["score"] is None:
            d.rectangle(rect(c), outline=(255, 255, 255, 40))
        else:
            d.rectangle(rect(c), fill=couleur(c["score"]) + (110,), outline=(255, 255, 255, 60))
    f = police(max(12, int(taille * k * 0.35)))
    for n, c in enumerate(prioritaires, 1):
        x0, y0, x1, y1 = rect(c)
        d.rectangle((x0, y0, x1, y1), outline=(255, 255, 255, 255), width=3)
        d.text((x0 + 4, y0 + 2), str(n), fill=(255, 255, 255, 255), font=f,
               stroke_width=2, stroke_fill=(0, 0, 0, 255))
    return Image.alpha_composite(fond, calque).convert("RGB")


# ---------------------------------------------------------------- releve complet
def analyser(chemin, position=None, taille=TAILLE_CASE, temperature=None, humidite=None,
             seuil=0.70, modele=None, etiquettes=None, threads=4, max_cases_modele=200,
             sans_modele=False, dossier=None, quand=None, climat_24h=None, decideur=None):
    """Analyse une photo de parcelle. Renvoie (releve, photo_reduite, carte).
    `climat_24h` : resume de materiel.esp32.resume_climat (heures humides, min, max).
    `decideur` : tete_terrain.Decideur (par defaut regle par [modele] de station.ini)."""
    modele = modele or os.path.join(ICI, "tomato_resnet50_v1.tflite")
    etiquettes = etiquettes or os.path.join(ICI, "labels.txt")
    version_modele = None if sans_modele else os.path.splitext(os.path.basename(modele))[0]
    dossier = dossier or os.path.join(ICI, "captures")
    quand = quand or datetime.now().astimezone()
    t0 = time.perf_counter()

    img = Image.open(chemin).convert("RGB")
    largeur, hauteur = img.size
    lignes, colonnes, ox, oy = grille(largeur, hauteur, taille)
    if lignes == 0 or colonnes == 0:
        raise ValueError(f"image trop petite ({largeur}x{hauteur}) pour des cases de {taille} px")
    feuille_ok, raison, controle = verifier_feuille(img)       # photo globale : nuit, flou...
    part_veg, vert, part_jaune = mesures_cases(img, lignes, colonnes, ox, oy, taille)
    c24 = {k: v for k, v in (climat_24h or {}).items()
           if k in ("heures_humides_24h", "t_min_24h", "t_max_24h", "mesures_24h")}
    climat = risque_climat(temperature, humidite, c24.get("heures_humides_24h"))

    # Niveau 2 : modele de feuille sur les cases pleines de vegetal (les plus pleines d'abord)
    diagnostics, duree_modele = {}, 0
    if feuille_ok and not sans_modele:
        if decideur is None:
            import tete_terrain
            try:
                config = __import__("hreth_envoi").lire_config()
            except Exception:
                config = {}
            m = config["modele"] if "modele" in config else {}
            seuil_sim = m.get("seuil_similarite", "").strip()
            decideur = tete_terrain.Decideur(modele, etiquettes, decision=m.get("decision", "terrain").strip().lower(),
                                             threads=threads, seuil_origine=seuil,
                                             seuil_similarite=float(seuil_sim) if seuil_sim else None)
        version_modele = decideur.version
        a_analyser = sorted(((part_veg[i, j], i, j) for i in range(lignes) for j in range(colonnes)
                             if part_veg[i, j] >= PART_VEGETALE_MODELE_MIN), reverse=True)
        tm = time.perf_counter()
        for _, i, j in a_analyser[:max_cases_modele]:
            x0, y0 = ox + j * taille, oy + i * taille
            diagnostics[(i, j)] = decideur.analyser(vers_tenseur(img.crop((x0, y0, x0 + taille, y0 + taille))))
        duree_modele = round(1000 * (time.perf_counter() - tm))

    # Evolution par rapport aux releves precedents
    cle = (lignes, colonnes, taille, largeur, hauteur)
    with ouvrir_historique(dossier) as base:
        references = releves_de_reference(base, quand, position, cle)

    cases = []
    for i in range(lignes):
        for j in range(colonnes):
            pv = float(part_veg[i, j])
            v = None if math.isnan(vert[i, j]) else round(float(vert[i, j]), 4)
            pj = None if math.isnan(part_jaune[i, j]) else round(float(part_jaune[i, j]), 3)
            case = {"ligne": i, "colonne": j, "part_vegetale": round(pv, 3), "vert_moyen": v,
                    "part_jaune": pj, "classe": None, "nom": None, "confiance": None,
                    "p_maladie": None, "delta_vert_precedent": None, "delta_vert_j7": None,
                    "statut": "sol", "score": None}
            if pv >= PART_VEGETALE_CASE_MIN:
                case["statut"] = "vegetal"
                for nom, ref in references.items():
                    ancien = ref.get((i, j))
                    if ancien and ancien[0] is not None and ancien[1] >= PART_VEGETALE_CASE_MIN and v is not None:
                        case["delta_vert_" + nom] = round(v - ancien[0], 4)
                deltas = [d for d in (case["delta_vert_precedent"], case["delta_vert_j7"]) if d is not None]
                degradation = min(1.0, max(0.0, -min(deltas)) / DEGRADATION_MAX) if deltas else None
                d = diagnostics.get((i, j))
                if d and d["statut"] != "non_reconnu":
                    case.update({k: d[k] for k in ("classe", "nom", "confiance", "p_maladie", "statut")})
                elif d:                       # vegetal, mais pas une feuille de tomate connue : pas de modele
                    case["non_reconnu"] = True
                # Photo inexploitable (nuit, flou, pas assez de vegetal) : mesures gardees pour
                # l'analyse, mais aucun score, donc aucun niveau ni alerte.
                if feuille_ok:
                    case["score"] = score_case(case["p_maladie"], pj, degradation, climat)
            cases.append(case)

    notes = [c for c in cases if c["score"] is not None]
    prioritaires = sorted(notes, key=lambda c: c["score"], reverse=True)[:5]
    par_classe = {}
    for c in cases:
        if c["statut"] == "maladie":
            par_classe[c["classe"]] = par_classe.get(c["classe"], 0) + 1
    score_max = max((c["score"] for c in notes), default=None)
    resume = {
        "cases": len(cases), "cases_vegetales": len(notes),
        "cases_analysees": len(diagnostics),
        "cases_non_reconnues": sum(1 for d in diagnostics.values() if d["statut"] == "non_reconnu"),
        "cases_malades": sum(par_classe.values()), "cases_malades_par_classe": par_classe,
        "score_max": score_max,
        "score_moyen": round(sum(c["score"] for c in notes) / len(notes)) if notes else None,
        "niveau": None if score_max is None else "rouge" if score_max >= 70 else
                  "orange" if score_max >= 40 else "vert",
        "zones_prioritaires": [{k: c[k] for k in ("ligne", "colonne", "score", "statut", "nom")}
                               for c in prioritaires],
        "comparaison": {nom: ref["_horodatage"] for nom, ref in references.items()},
    }
    releve = {
        "id": str(uuid.uuid4()), "type": "releve", "horodatage": quand.isoformat(timespec="seconds"),
        "position": position, "image": os.path.basename(chemin),
        "version_modele": version_modele,
        "grille": {"lignes": lignes, "colonnes": colonnes, "taille_case_px": taille,
                   "origine_x": ox, "origine_y": oy, "largeur_image": largeur, "hauteur_image": hauteur},
        "controle": {"exploitable": feuille_ok, "raison": raison or None, **controle},
        "meteo": {"temperature_c": temperature, "humidite_pct": humidite, "risque_climat": climat, **c24},
        "resume": resume, "cases": cases,
        "durees_ms": {"modele": duree_modele, "total": round(1000 * (time.perf_counter() - t0))},
    }

    # Historique, pour l'evolution des prochains jours (pas les photos inexploitables : nuit, flou)
    if feuille_ok:
        with ouvrir_historique(dossier) as base:
            base.execute("INSERT INTO releves VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (releve["id"], quand.isoformat(), position, *cle))
            base.executemany("INSERT INTO cases VALUES (?, ?, ?, ?, ?, ?, ?)",
                             [(releve["id"], c["ligne"], c["colonne"], c["part_vegetale"], c["vert_moyen"],
                               c["part_jaune"], c["p_maladie"]) for c in cases])

    k = min(1.0, LARGEUR_REDUITE / largeur)
    reduite = img.resize((round(largeur * k), round(hauteur * k)), Image.BILINEAR)
    carte = dessiner_carte(reduite, cases, prioritaires, k, ox, oy, taille)
    return releve, reduite, carte


def faire_releve(position=None, image=None, temperature=None, humidite=None, climat_24h=None,
                 dossier=None, quand=None, taille=TAILLE_CASE, seuil=0.70, max_cases_modele=200,
                 sans_modele=False, mettre_en_file=True, photographe=None):
    """Photo (ou image donnee) -> analyse -> fichiers dans captures/releves/ -> file d'envoi.
    Utilise par la ligne de commande et par hreth_cycle.py. Renvoie un dictionnaire de resultat."""
    dossier = dossier or os.path.join(ICI, "captures")
    quand = quand or datetime.now().astimezone()
    dossier_releves = os.path.join(dossier, "releves")
    os.makedirs(dossier_releves, exist_ok=True)
    base_nom = os.path.join(dossier_releves, quand.strftime("%Y-%m-%d_%H-%M-%S") + (f"_{position}" if position else ""))
    chemin = image or (photographe or photographier)(base_nom + ".jpg")

    releve, reduite, carte = analyser(chemin, position, taille, temperature, humidite, seuil,
                                      max_cases_modele=max_cases_modele, sans_modele=sans_modele,
                                      dossier=dossier, quand=quand, climat_24h=climat_24h)
    reduite.save(base_nom + "_reduite.jpg", "JPEG", quality=75, optimize=True)
    carte.save(base_nom + "_carte.jpg", "JPEG", quality=80, optimize=True)
    with open(base_nom + ".json", "w", encoding="utf-8") as f:
        json.dump(releve, f, ensure_ascii=False, indent=1)

    en_file = False
    if mettre_en_file:                   # une panne ici ne doit jamais casser le releve
        try:
            import hreth_envoi
            station = hreth_envoi.lire_config()["station"]["nom"]
            hreth_envoi.ajouter_releve(dict(releve, station=station), base_nom + "_reduite.jpg")
            en_file = True
        except Exception as e:
            print(f"[envoi] {e}", file=sys.stderr)
    return {"releve": releve, "carte": base_nom + "_carte.jpg", "en_file": en_file}


def main():
    p = argparse.ArgumentParser(description="Relevé quotidien d'une parcelle (HRETH-TECH)")
    p.add_argument("--image", help="photo à analyser ; sans cette option, on prend une photo")
    p.add_argument("--position", help="position de la caméra (pos0, pos1...)")
    p.add_argument("--taille-case", type=int, default=TAILLE_CASE, help="côté d'une case en px")
    p.add_argument("--temperature", type=float, help="°C (DHT22)")
    p.add_argument("--humidite", type=float, help="%% d'humidité (DHT22)")
    p.add_argument("--seuil", type=float, default=0.70, help="confiance minimale du modèle")
    p.add_argument("--max-cases-modele", type=int, default=200, help="limite de temps de calcul")
    p.add_argument("--sans-modele", action="store_true", help="niveau 1 seulement (pas d'IA)")
    p.add_argument("--dossier", default=os.path.join(ICI, "captures"))
    p.add_argument("--envoyer", action="store_true", help="envoyer la file au serveur juste après")
    p.add_argument("--date", help="date de la photo (ISO, ex. 2026-11-27T10:00) pour une ancienne image")
    a = p.parse_args()
    quand = datetime.fromisoformat(a.date).astimezone() if a.date else datetime.now().astimezone()

    try:
        resultat = faire_releve(a.position, a.image, a.temperature, a.humidite, dossier=a.dossier, quand=quand,
                                taille=a.taille_case, seuil=a.seuil, max_cases_modele=a.max_cases_modele,
                                sans_modele=a.sans_modele)
    except ValueError as e:
        raise SystemExit(f"Erreur : {e}")
    releve = resultat["releve"]
    r = releve["resume"]
    print(json.dumps({"releve": releve["id"], "exploitable": releve["controle"]["exploitable"],
                      "raison": releve["controle"]["raison"], **{k: r[k] for k in (
                          "niveau", "score_max", "score_moyen", "cases", "cases_vegetales",
                          "cases_analysees", "cases_malades", "cases_malades_par_classe")},
                      "zones_prioritaires": r["zones_prioritaires"], "durees_ms": releve["durees_ms"],
                      "carte": resultat["carte"]}, ensure_ascii=False))
    if a.envoyer:
        try:
            import hreth_envoi
            print(json.dumps({"envoi": hreth_envoi.envoyer()}, ensure_ascii=False))
        except Exception as e:
            print(f"[envoi] {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
