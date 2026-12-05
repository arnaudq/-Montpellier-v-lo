"""Étape 2 (complément) : profil des contributeurs OpenStreetMap du réseau cyclable.

Qui fait évoluer les aménagements cyclables de la commune dans OpenStreetMap : les services de la
collectivité, quelques bénévoles très actifs ou beaucoup de contributeurs occasionnels ?

Entrée : 01_donnees/brutes/<commune>/osm_amenagements_historique.geojson (historique ohsome, avec métadonnées)
Source : API OpenStreetMap (changesets), pour le compte et l'outil d'édition de chaque modification
Sortie : 02_traitement/sorties/<commune>/contributeurs.json

Une modification est une nouvelle version d'un objet OSM qui touche à ses attributs vélo : création d'un
aménagement, ajout ou changement de cycleway*, bicycle*, oneway:bicycle, etc. Elle est comptée une fois
par objet et par changeset. Les déplacements de nœuds et les changements d'autres attributs (nom,
vitesse…) ne comptent pas. Les suppressions n'apparaissent pas dans l'historique et ne comptent pas.
Une version remplacée ou supprimée moins de 24 h après sa création ne compte pas non plus : vandalisme
annulé, erreur aussitôt corrigée. Sans ce filtre, une vague de vandalisme (juin 2024 à Montreuil) ajoute
des comptes qui n'ont rien laissé dans les données, et le résultat dépend de la complétude de la source.

Données personnelles : les pseudos OSM en sont. Ils restent en mémoire le temps du calcul et ne sont
écrits nulle part : la sortie ne contient que des agrégats (nombre de comptes, concentration, outils).
Seuls les comptes d'organisation déclarés dans config.COMPTES_OFFICIELS sont reconnus, par leur nom.

Usage : python 02_traitement/contributeurs.py [--commune <code INSEE>]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config as C  # noqa: E402

API_CHANGESETS = "https://api.openstreetmap.org/api/0.6/changesets.json"
PAR_REQUETE = 100  # nombre maximal de changesets par requête accepté par l'API
# Attributs qui décrivent l'aménagement cyclable d'une voie (la clé elle-même ou ses sous-clés)
CLES_VELO = ("cycleway", "bicycle", "oneway:bicycle", "bicycle_road", "cyclestreet", "segregated")
# Outils d'édition, reconnus par le début de l'attribut created_by du changeset (en minuscules)
OUTILS = [("streetcomplete", "StreetComplete"), ("every door", "Every Door"), ("vespucci", "Vespucci"),
          ("go map!!", "Go Map!!"), ("osmand", "OsmAnd"), ("mapcomplete", "MapComplete"),
          ("organic maps", "Organic Maps"), ("comaps", "Organic Maps"), ("maps.me", "Organic Maps"),
          ("josm", "JOSM"), ("rapid", "Rapid"), ("id ", "iD"), ("potlatch", "Potlatch"), ("level0", "Level0")]
# Applications utilisées sur le terrain, téléphone en main
MOBILES = {"StreetComplete", "Every Door", "Vespucci", "Go Map!!", "OsmAnd", "MapComplete", "Organic Maps"}
AUTRES = "Autres outils"
SEUIL_OUTIL = 0.02  # un outil sous 2 % des modifications de la période rejoint « Autres outils »
DUREE_MIN_S = 24 * 3600  # une version remplacée ou supprimée plus vite n'est pas une modification durable


def log(msg: str) -> None:
    print(f"[contributeurs {datetime.now():%H:%M:%S}] {msg}", flush=True)


def outil(created_by: str) -> str:
    c = (created_by or "").strip().lower()
    return next((nom for debut, nom in OUTILS if c.startswith(debut)), AUTRES)


def signature_velo(props: dict) -> tuple:
    """Attributs vélo d'une version : deux versions de même signature décrivent le même aménagement."""
    sig = [(k, v) for k, v in props.items() if any(k == c or k.startswith(c + ":") for c in CLES_VELO)]
    if props.get("highway") == "cycleway":
        sig.append(("highway", "cycleway"))
    return tuple(sorted(sig))


def _date(texte: str) -> datetime:
    """« 2026-07-27T09:00Z » ou « 2026-07-27T09:00:00Z » -> date UTC."""
    return datetime.fromisoformat(texte.replace("Z", "+00:00"))


def modifications(features: list[dict], debut: str, fin: str) -> list[tuple[int, int]]:
    """(changeset, année) de chaque modification durable des attributs vélo, une fois par objet et par changeset."""
    par_objet, vie = defaultdict(list), {}
    for f in features:
        p = f["properties"]
        par_objet[p["@osmId"]].append(p)
        # Durée de vie d'une version, toutes ses géométries confondues (un nœud déplacé découpe la version)
        cle, a, b = (p["@osmId"], p["@version"]), _date(p["@validFrom"]), _date(p["@validTo"])
        a0, b0 = vie.get(cle, (a, b))
        vie[cle] = (min(a, a0), max(b, b0))
    t_fin = _date(fin)
    vues, res = set(), []
    for objet, versions in par_objet.items():
        versions.sort(key=lambda p: p["@validFrom"])
        sig_avant, fin_avant = None, None
        for p in versions:
            a, b = vie[(objet, p["@version"])]
            if b < t_fin and (b - a).total_seconds() < DUREE_MIN_S:
                fin_avant = p["@validTo"]  # version éphémère ignorée, sans rompre la continuité de l'objet
                continue
            sig = signature_velo(p)
            # Apparition (création, ajout d'un attribut vélo, entrée dans la zone) ou changement des attributs vélo.
            # Les versions qui démarrent au début de la période décrivent l'existant, pas une modification.
            apparition = p["@validFrom"] != fin_avant
            if p["@validFrom"] > debut and (apparition or sig != sig_avant):
                cle = (objet, p["@changesetId"])
                if cle not in vues:
                    vues.add(cle)
                    res.append((p["@changesetId"], int(p["@validFrom"][:4])))
            sig_avant, fin_avant = sig, p["@validTo"]
    return res


def changesets(ids: set[int]) -> dict[int, tuple]:
    """changeset -> (compte, pseudo, outil). Les pseudos ne quittent pas la mémoire."""
    session = requests.Session()
    session.headers["User-Agent"] = C.USER_AGENT
    ids_tries, res = sorted(ids), {}
    for i in range(0, len(ids_tries), PAR_REQUETE):
        lot = ids_tries[i:i + PAR_REQUETE]
        attente = 10
        for essai in range(1, 6):
            try:
                r = session.get(API_CHANGESETS, params={"changesets": ",".join(map(str, lot))}, timeout=60)
                if r.status_code == 200:
                    break
                log(f"  HTTP {r.status_code} sur l'API OSM (essai {essai}/5)")
            except requests.RequestException as exc:
                log(f"  {type(exc).__name__} sur l'API OSM (essai {essai}/5)")
            time.sleep(attente)
            attente *= 2
        else:
            raise RuntimeError("API OpenStreetMap injoignable")
        for c in r.json().get("changesets", []):
            res[c["id"]] = (c.get("uid"), (c.get("user") or "").lower(), outil((c.get("tags") or {}).get("created_by", "")))
        if (i // PAR_REQUETE) % 10 == 9:
            log(f"  {i + len(lot)} / {len(ids_tries)} changesets")
        time.sleep(1)  # usage raisonnable de l'API publique
    return res


def profil(mods: list[dict], a0: int, a1: int, avec_officiels: bool) -> dict:
    """Agrégats d'une période : aucun identifiant de compte n'en sort."""
    m = [x for x in mods if a0 <= x["annee"] <= a1]
    n = len(m)
    if not n:
        return {"modifications": 0, "contributeurs": 0}
    par_compte = sorted(Counter(x["compte"] for x in m).values(), reverse=True)
    cumul, moitie = 0, 0
    while cumul < n / 2:
        cumul += par_compte[moitie]
        moitie += 1
    outils = Counter(x["outil"] for x in m)
    lignes = [{"outil": o, "part": round(v / n, 3)} for o, v in outils.most_common() if o != AUTRES and v / n >= SEUIL_OUTIL]
    reste = n - sum(outils[x["outil"]] for x in lignes)
    if reste:
        lignes.append({"outil": AUTRES, "part": round(reste / n, 3)})
    return {
        "modifications": n,
        "contributeurs": len(par_compte),
        "comptes_moitie": moitie,  # nombre de comptes qui font la moitié des modifications
        "part_1": round(par_compte[0] / n, 3),
        "part_5": round(sum(par_compte[:5]) / n, 3),
        "part_10": round(sum(par_compte[:10]) / n, 3),
        "comptes_une_modif": sum(1 for v in par_compte if v == 1),
        "part_mobile": round(sum(v for o, v in outils.items() if o in MOBILES) / n, 3),
        "part_officiels": round(sum(1 for x in m if x["officiel"]) / n, 3) if avec_officiels else None,
        "outils": lignes,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--commune", help="code INSEE de la commune (lu par config.py ; Montreuil par défaut)")
    ap.parse_args()

    source = C.DIR_BRUTES / "osm_amenagements_historique.geojson"
    if not source.exists():
        log(f"{source.relative_to(C.ROOT)} absent : lancer d'abord 01_donnees/collecte.py")
        return 1
    manifest = json.loads((C.DIR_BRUTES / "manifest.json").read_text(encoding="utf-8"))
    date_osm = manifest["osm_date_donnees"]
    a0, a1 = C.ANNEE_REFERENCE, int(date_osm[:4])
    log(f"Commune : {C.NOM_COMMUNE} ({C.CODE_INSEE}), modifications du {a0}-01-01 au {date_osm[:10]}")

    features = json.loads(source.read_text(encoding="utf-8"))["features"]
    if features and "@changesetId" not in features[0]["properties"]:
        log("Historique sans métadonnées (@changesetId) : relancer 01_donnees/collecte.py")
        return 1
    mods = modifications(features, f"{a0}-01-01T00:00:00Z", date_osm)
    ids = {cs for cs, _ in mods}
    log(f"{len(mods)} modifications des attributs vélo, réparties dans {len(ids)} changesets ; auteurs lus sur l'API OSM")
    auteurs = changesets(ids)
    introuvables = len(ids - auteurs.keys())

    officiels = {p.lower() for p in C.COMPTES_OFFICIELS.get(C.CODE_INSEE, [])}
    lignes = []
    for cs, annee in mods:
        uid, pseudo, o = auteurs.get(cs, (None, "", AUTRES))
        lignes.append({"annee": annee, "compte": uid if uid is not None else f"changeset {cs}",
                       "outil": o, "officiel": bool(pseudo) and pseudo in officiels})
    del auteurs  # plus aucun pseudo en mémoire au-delà de ce point

    premiere = {}
    for x in sorted(lignes, key=lambda x: x["annee"]):
        premiere.setdefault(x["compte"], x["annee"])
    par_annee = []
    for a in range(a0, a1 + 1):
        m = [x for x in lignes if x["annee"] == a]
        par_annee.append({"annee": a, "modifications": len(m), "contributeurs": len({x["compte"] for x in m}),
                          "nouveaux": sum(1 for v in premiere.values() if v == a)})
    # Mêmes périodes que le tableau de bord : tout, mandats, années
    avec_officiels = bool(officiels)
    periodes = {"tout": profil(lignes, a0, a1, avec_officiels)}
    for mandat in C.MANDATS:
        periodes[mandat["id"]] = profil(lignes, mandat["debut"], min(mandat["fin"], a1), avec_officiels)
    for a in range(a0, a1 + 1):
        periodes[f"a{a}"] = profil(lignes, a, a, avec_officiels)

    sortie = {
        "meta": {
            "commune": C.NOM_COMMUNE, "code_insee": C.CODE_INSEE, "date_donnees_osm": date_osm[:10],
            "annee_debut": a0, "annee_fin": a1,
            "date_calcul": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "comptes_officiels_declares": len(officiels), "changesets_introuvables": introuvables,
            "sources": "Historique OpenStreetMap (API ohsome) et changesets (API OpenStreetMap)",
            "methode": "Une modification est une version d'objet qui crée ou change ses attributs vélo, "
                       "comptée une fois par objet et par changeset, si elle a duré au moins 24 h "
                       "(vandalisme annulé et erreurs aussitôt corrigées exclus). Aucun pseudo n'est conservé.",
        },
        "par_annee": par_annee,
        "periodes": periodes,
    }
    chemin = C.DIR_SORTIES / "contributeurs.json"
    chemin.write_text(json.dumps(sortie, ensure_ascii=False, indent=1), encoding="utf-8")

    t = periodes["tout"]
    log(f"{t['contributeurs']} comptes, {t['modifications']} modifications ; la moitié par {t['comptes_moitie']} compte(s), "
        f"les 10 plus actifs : {t['part_10']:.0%} ; applis mobiles : {t['part_mobile']:.0%}"
        + (f" ; comptes officiels : {t['part_officiels']:.0%}" if avec_officiels else " ; aucun compte officiel déclaré"))
    log("Outils : " + ", ".join(f"{x['outil']} {x['part']:.0%}" for x in t["outils"]))
    if introuvables:
        log(f"{introuvables} changeset(s) introuvable(s) sur l'API OSM : comptés comme comptes distincts")
    log(f"-> {chemin.relative_to(C.ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
