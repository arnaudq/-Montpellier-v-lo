"""Étape 1 : collecte multi-sources.

Sources (toutes ouvertes) :
  * limite communale ............ API Découpage administratif (geo.api.gouv.fr)
  * IRIS -> quartiers ........... Géoplateforme IGN, WFS STATISTICALUNITS.IRISGE
  * aménagements cyclables ...... OpenStreetMap, historique complet via l'API ohsome v2
  * stationnement et vélos en libre-service . OpenStreetMap, historique complet via ohsome v2
  * linéaire de voirie .......... OpenStreetMap via ohsome v2 (série annuelle, puis découpage par IRIS)

L'API ohsome v2 demande une clé gratuite (https://account.heigit.org/), lue dans le fichier
.env à la racine du dépôt (jamais versionné), sinon dans la variable d'environnement
OHSOME_API_KEY (secret du même nom sur GitHub).
Ses extractions arrivent en Parquet : elles sont converties dans le format GeoJSON de la v1
(@osmId, @validFrom, @validTo, @version, @changesetId et attributs OSM), lu par les étapes
suivantes. Les pseudos et identifiants des contributeurs ne sont pas enregistrés.

Chaque fichier brut est tracé dans 01_donnees/brutes/<commune>/manifest.json
(URL, date d'extraction, nombre d'objets, empreinte SHA-256).

Usage : python 01_donnees/collecte.py [--commune <code INSEE>]
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pyarrow.parquet as pq
import requests
import shapely
from shapely.geometry import mapping

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config as C  # noqa: E402

SESSION = requests.Session()
SESSION.headers["User-Agent"] = C.USER_AGENT

# Filtre ohsome : tout ce qui peut porter un aménagement cyclable.
# La classification fine (et l'exclusion des cycleway=no) se fait à l'étape 2.
FILTRE_AMENAGEMENTS = (
    "type:way and ("
    " highway=cycleway"
    " or (highway in (path, footway, pedestrian, bridleway, track, service) and bicycle=designated)"
    " or cycleway=* or \"cycleway:left\"=* or \"cycleway:right\"=* or \"cycleway:both\"=*"
    " or \"oneway:bicycle\"=no or bicycle_road=yes or cyclestreet=yes"
    ")"
)
FILTRE_STATIONNEMENT = "amenity in (bicycle_parking, bicycle_rental)"
FILTRE_VOIRIE = (
    "type:way and highway in (primary, primary_link, secondary, secondary_link, "
    "tertiary, tertiary_link, unclassified, residential, living_street)"
)


def log(msg: str) -> None:
    print(f"[collecte {datetime.now():%H:%M:%S}] {msg}", flush=True)


def requete(methode: str, url: str, essais: int = 5, **kw) -> requests.Response:
    """Requête HTTP avec reprise exponentielle (serveurs publics parfois saturés, limite de débit d'ohsome)."""
    attente, delai = 10, kw.pop("timeout", 600)
    for i in range(1, essais + 1):
        try:
            r = SESSION.request(methode, url, timeout=delai, **kw)
            if r.status_code == 200:
                return r
            if r.status_code in (400, 401, 403, 404, 422):  # requête refusée : inutile de réessayer
                raise RuntimeError(f"HTTP {r.status_code} sur {url} : {r.text[:300]}")
            log(f"  HTTP {r.status_code} sur {url} (essai {i}/{essais})")
        except requests.RequestException as exc:
            log(f"  {type(exc).__name__} sur {url} (essai {i}/{essais})")
        if i < essais:
            time.sleep(attente)
            attente *= 2
    raise RuntimeError(f"Échec définitif : {url}")


# ---------------------------------------------------------------------------
# API ohsome v2
# ---------------------------------------------------------------------------
def _cle_ohsome() -> str:
    """Clé de l'API ohsome : fichier .env à la racine du dépôt (jamais versionné), sinon variable d'environnement."""
    fichier = C.ROOT / ".env"
    if fichier.exists():
        for ligne in fichier.read_text(encoding="utf-8-sig").splitlines():
            nom, _, valeur = ligne.partition("=")
            valeur = valeur.strip().strip("\"'")
            if nom.strip() == "OHSOME_API_KEY" and valeur:
                return valeur
    return os.environ.get("OHSOME_API_KEY", "").strip()


CLE_OHSOME = _cle_ohsome()
FMT = "%Y-%m-%dT%H:%M:%SZ"


def ohsome(chemin: str, corps: dict) -> requests.Response:
    """POST sur l'API ohsome v2, avec la clé d'API (15 requêtes par minute au plus)."""
    return requete("POST", f"{C.OHSOME}{chemin}", json=corps, headers={"authorization": CLE_OHSOME})


def aoi(gdf: gpd.GeoDataFrame, tampon=0, simpl=3) -> dict:
    """Zone d'intérêt au format attendu par ohsome : une géométrie GeoJSON (Polygon ou MultiPolygon)."""
    g = gdf.to_crs(C.CRS_METRIQUE).geometry.union_all()
    g = (g.buffer(tampon) if tampon else g).simplify(simpl)
    return mapping(gpd.GeoSeries([g], crs=C.CRS_METRIQUE).to_crs(C.CRS_WEB).iloc[0])


def lire_parquet(contenu: bytes) -> list[dict]:
    """Lignes d'une extraction ohsome (Parquet), attributs OSM en dictionnaire et géométrie décodée."""
    table = pq.read_table(io.BytesIO(contenu))
    colonnes = ["osm_type", "osm_id", "edit_timestamp", "valid_to_timestamp", "version", "changeset_id", "tags", "geom"]
    lignes = table.select(colonnes).to_pylist()
    for x in lignes:
        x["tags"] = dict(x["tags"] or [])
        x["geom"] = shapely.from_wkb(x["geom"]) if x["geom"] else None
    return lignes


def suppressions(objets: dict[str, int]) -> dict[str, pd.Timestamp]:
    """Date de disparition d'objets absents de l'état final : celle de leur version suivante, lue sur l'API OSM.

    L'extraction ohsome v2 date la fin d'une version à la version suivante, mais pas à la suppression de l'objet
    (date fictive 2222-01-01). Les versions suivantes sont demandées par lots de 100 (« 123v4 ») ; si un lot
    est refusé (version inexistante), elles sont redemandées une à une. Sans version suivante, l'objet existe encore.
    """
    api = "https://api.openstreetmap.org/api/0.6"
    res, par_type = {}, {}
    for cle, version in objets.items():
        t, i = cle.split("/")
        par_type.setdefault(t, []).append((i, version + 1))
    for t, ids in par_type.items():
        for k in range(0, len(ids), 100):
            lot = ids[k:k + 100]
            try:
                elements = requete("GET", f"{api}/{t}s.json?{t}s={','.join(f'{i}v{v}' for i, v in lot)}", timeout=120).json()["elements"]
            except RuntimeError:
                elements = []
                for i, v in lot:
                    try:
                        elements += requete("GET", f"{api}/{t}/{i}/{v}.json", essais=2, timeout=60).json()["elements"]
                    except RuntimeError:
                        pass  # pas de version suivante : l'objet existe toujours
                    time.sleep(0.5)
            for e in elements:
                res[f"{e['type']}/{e['id']}"] = pd.Timestamp(e["timestamp"])
            time.sleep(1)
    return res


def historique(filtre: str, zone: dict, debut: str, fin: str) -> tuple[bytes, int, int]:
    """Historique complet d'un thème OSM sur la période, au format GeoJSON de l'API ohsome v1.

    Une ligne par version (et par changement de géométrie) : @validFrom est ramené au début de la période
    pour l'existant, @validTo vaut la fin de la période pour l'état actuel. Ni pseudo ni identifiant de
    contributeur n'est gardé.
    """
    corps = {"aoi": zone, "filter": filtre, "clip": True}
    lignes = lire_parquet(ohsome("/extraction/features.parquet", {**corps, "time": {"start": debut, "end": fin}}).content)
    presents = {f"{x['osm_type']}/{x['osm_id']}" for x in lire_parquet(ohsome("/extraction/features.parquet", {**corps, "time": fin}).content)}
    t0, t1 = pd.Timestamp(debut), pd.Timestamp(fin)
    # Objets dont la dernière version reste ouverte mais qui ne sont plus là à la fin : supprimés ou sortis de la zone
    dernieres = {}
    for x in lignes:
        cle = f"{x['osm_type']}/{x['osm_id']}"
        if x["valid_to_timestamp"] > t1 and cle not in presents:
            dernieres[cle] = max(dernieres.get(cle, 0), x["version"])
    disparus = suppressions(dernieres) if dernieres else {}
    features = []
    for x in lignes:
        cle = f"{x['osm_type']}/{x['osm_id']}"
        vf = max(pd.Timestamp(x["edit_timestamp"]), t0)
        vt = min(pd.Timestamp(x["valid_to_timestamp"]), t1)
        if x["valid_to_timestamp"] > t1 and cle in dernieres:
            vt = min(disparus.get(cle, t1), t1)
        if vt.strftime(FMT) <= vf.strftime(FMT) or x["geom"] is None:
            continue  # version hors de la période, ou de moins d'une seconde
        features.append({"type": "Feature", "geometry": mapping(x["geom"]), "properties": {
            **x["tags"], "@osmId": cle, "@osmType": x["osm_type"], "@version": x["version"],
            "@changesetId": x["changeset_id"], "@validFrom": vf.strftime(FMT), "@validTo": vt.strftime(FMT)}})
    contenu = json.dumps({"type": "FeatureCollection", "features": features}, ensure_ascii=False).encode("utf-8")
    return contenu, len(features), len(dernieres)


def ecrire(nom: str, contenu: bytes, manifest: list, source: str, url: str, nb: int | None) -> Path:
    chemin = C.DIR_BRUTES / nom
    chemin.write_bytes(contenu)
    manifest.append({
        "fichier": nom,
        "source": source,
        "url": url,
        "extrait_le": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "nb_objets": nb,
        "octets": len(contenu),
        "sha256": hashlib.sha256(contenu).hexdigest(),
    })
    log(f"  -> {nom} ({nb if nb is not None else '-'} objets, {len(contenu)/1024:.0f} Ko)")
    return chemin


def main() -> None:
    manifest: list[dict] = []
    if not CLE_OHSOME:
        raise SystemExit("Clé d'API ohsome absente : en créer une gratuitement sur https://account.heigit.org/, puis la coller "
                         "dans le fichier .env à la racine du dépôt (OHSOME_API_KEY=...) ou dans la variable d'environnement "
                         "OHSOME_API_KEY (sur GitHub : secret OHSOME_API_KEY du dépôt).")
    log(f"Commune : {C.NOM_COMMUNE} ({C.CODE_INSEE}), dossier {C.DIR_BRUTES.relative_to(C.ROOT)}")

    # 1. Limite communale -----------------------------------------------------
    log("Limite communale (geo.api.gouv.fr)")
    url = f"{C.GEO_API}/communes/{C.CODE_INSEE}?format=geojson&geometry=contour&fields=nom,code,population,surface,codeDepartement"
    r = requete("GET", url, timeout=60)
    ecrire("commune.geojson", r.content, manifest, "API Découpage administratif", url, 1)
    commune = gpd.read_file(C.DIR_BRUTES / "commune.geojson")

    # 2. IRIS (Géoplateforme IGN) -----------------------------------------------
    log("Contours IRIS (Géoplateforme IGN, WFS)")
    params = {"service": "WFS", "version": "2.0.0", "request": "GetFeature",
              "typeNames": "STATISTICALUNITS.IRISGE:iris_ge", "outputFormat": "application/json",
              "CQL_FILTER": f"code_insee='{C.CODE_INSEE}'"}
    r = requete("GET", C.WFS_IGN, params=params, timeout=120)
    ecrire("iris.geojson", r.content, manifest, "IGN, contours IRIS", r.url, len(r.json()["features"]))
    iris = gpd.read_file(C.DIR_BRUTES / "iris.geojson")

    # 3. Fenêtre temporelle disponible chez ohsome ----------------------------------
    # Une seule date de fin pour toutes les requêtes : les données ohsome v2 sont mises à jour en continu
    meta = requete("GET", f"{C.OHSOME}/metadata", timeout=60).json()
    fin = pd.Timestamp(meta["temporalExtent"]["end"]).floor("s").strftime(FMT)
    debut = f"{C.ANNEE_REFERENCE}-01-01T00:00:00Z"
    log(f"Historique OSM disponible jusqu'au {fin}")

    zone = aoi(commune, tampon=60, simpl=5)
    url = f"{C.OHSOME}/extraction/features.parquet"

    # 4. Aménagements cyclables : historique complet --------------------------------
    log("Aménagements cyclables : historique complet OSM (ohsome v2)")
    contenu, nb, disparus = historique(FILTRE_AMENAGEMENTS, zone, debut, fin)
    log(f"  {disparus} objet(s) disparu(s) : date de disparition lue sur l'API OSM")
    ecrire("osm_amenagements_historique.geojson", contenu, manifest,
           "OpenStreetMap via ohsome v2 (extraction/features)", url, nb)

    # 5. Stationnement vélo et stations de vélos en libre-service ----------------------
    log("Stationnement vélo et vélos en libre-service : historique complet OSM (ohsome v2)")
    contenu, nb, disparus = historique(FILTRE_STATIONNEMENT, zone, debut, fin)
    log(f"  {disparus} objet(s) disparu(s) : date de disparition lue sur l'API OSM")
    ecrire("osm_stationnement_historique.geojson", contenu, manifest,
           "OpenStreetMap via ohsome v2 (extraction/features)", url, nb)

    # 6. Linéaire de voirie : commune (série annuelle) et IRIS (état actuel) ---------
    log("Linéaire de voirie : série annuelle (ohsome v2)")
    url_stats = f"{C.OHSOME}/stats/features/length.json"
    res = ohsome("/stats/features/length.json", {"aoi": aoi(commune, simpl=2), "filter": FILTRE_VOIRIE, "clip": True,
                                                 "time": {"start": debut, "end": fin, "interval": "P1Y"}}).json()["result"]
    serie = {"result": [{"timestamp": t, "value": v} for t, v in zip(res["timestamp"], res["value"])]}
    ecrire("voirie_longueur_annuelle.json", json.dumps(serie).encode("utf-8"), manifest,
           "OpenStreetMap via ohsome v2 (stats/features/length)", url_stats, len(serie["result"]))

    # La v2 n'a plus de regroupement par zone : la voirie actuelle est extraite une fois, puis mesurée par IRIS.
    # Marge de 5 m autour de la zone simplifiée : sans elle, les rues du bord sont rognées (environ 1 km de moins
    # que la série communale à Montreuil) ; la découpe exacte se fait ensuite sur chaque IRIS.
    log("Linéaire de voirie par IRIS : extraction des rues (ohsome v2), longueurs calculées en Lambert-93")
    rues = lire_parquet(ohsome("/extraction/features.parquet",
                               {"aoi": aoi(iris, tampon=5, simpl=2), "filter": FILTRE_VOIRIE, "clip": True,
                                "time": fin}).content)
    rues = gpd.GeoSeries([x["geom"] for x in rues if x["geom"] is not None], crs=C.CRS_WEB).to_crs(C.CRS_METRIQUE)
    groupes = []
    for code, geom in zip(iris["code_iris"], iris.to_crs(C.CRS_METRIQUE).geometry):
        proches = rues.iloc[rues.sindex.query(geom, predicate="intersects")]
        longueur = float(proches.intersection(geom).length.sum())
        groupes.append({"groupByObject": str(code), "result": [{"timestamp": fin, "value": round(longueur, 2)}]})
    ecrire("voirie_longueur_iris.json", json.dumps({"groupByResult": groupes}).encode("utf-8"), manifest,
           "OpenStreetMap via ohsome v2 (extraction/features, longueurs par IRIS)", url, len(iris))

    # 7. Manifeste ------------------------------------------------------------------
    (C.DIR_BRUTES / "manifest.json").write_text(json.dumps({
        "commune": C.NOM_COMMUNE, "code_insee": C.CODE_INSEE,
        "osm_date_donnees": fin, "periode_historique": [debut, fin],
        "fichiers": manifest}, ensure_ascii=False, indent=2), encoding="utf-8")
    log("Collecte terminée.")


if __name__ == "__main__":
    main()
