"""
Geo Oracle - Step 02: fetch roads and historical landslide records for Meghalaya.

What this does
--------------
1. Landslides: downloads every landslide report inside Meghalaya from NASA's
   Cooperative Open Online Landslide Repository (COOLR), which includes NASA's
   Global Landslide Catalog and citizen-science reports.
   -> data/raw/vector/landslides_nasa_coolr.geojson

2. Roads: downloads the OpenStreetMap extract for North-East India from
   Geofabrik (GeoPackage if offered, otherwise the ~90 MB .osm.pbf; only the
   first time), keeps the roads inside Meghalaya and groups them into four classes.
   -> data/raw/vector/roads_osm.gpkg

Needs step 01 to have run first (it uses the saved Meghalaya boundary).

Usage (inside the activated .venv):
    python scripts/02_fetch_vectors.py
    python scripts/02_fetch_vectors.py --skip-roads        # landslides only
    python scripts/02_fetch_vectors.py --skip-landslides   # roads only
"""

from __future__ import annotations

import argparse
import sys
import zipfile
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pyogrio
import requests

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parents[1]
RAW_DIR = ROOT / "data" / "raw"
VECTOR_DIR = RAW_DIR / "vector"
DOWNLOAD_DIR = RAW_DIR / "downloads"
BOUNDARY_FILE = VECTOR_DIR / "meghalaya_boundary.geojson"

METRIC_CRS = "EPSG:32646"  # same UTM zone as the rasters from step 01
BBOX = (89.7, 24.9, 92.9, 26.2)  # lon/lat box around Meghalaya
BORDER_BUFFER_M = 2000

# NASA has moved this service before, so we try a few known addresses in order.
COOLR_URLS = [
    "https://gis.earthdata.nasa.gov/gis05/rest/services/Landslides/COOLR_Reports_Points/FeatureServer/0/query",
    "https://gis.earthdata.nasa.gov/gis05/rest/services/Landslides/COOLR_Reports_Points/MapServer/0/query",
    "https://maps.nccs.nasa.gov/mapping/rest/services/COOLR/COOLR_Reports_Point/FeatureServer/0/query",
]
# Geofabrik stopped offering shapefiles. We try the GeoPackage first, then the raw .osm.pbf.
GEOFABRIK_BASE = "https://download.geofabrik.de/asia/india/north-eastern-zone-latest"
ROAD_SOURCES = [
    (f"{GEOFABRIK_BASE}-free.gpkg.zip", "north-eastern-zone-latest-free.gpkg.zip"),
    (f"{GEOFABRIK_BASE}.osm.pbf", "north-eastern-zone-latest.osm.pbf"),
]
MIN_VALID_BYTES = 1_000_000  # anything smaller is an error page, not map data

# OSM road types we keep, grouped into the classes the dashboard will use.
ROAD_GROUPS = {
    "highway": ["motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link"],
    "major": ["secondary", "secondary_link", "tertiary", "tertiary_link"],
    "local": ["unclassified", "residential", "service", "living_street"],
    "track": ["track", "track_grade1", "track_grade2", "track_grade3", "track_grade4", "track_grade5"],
}
FCLASS_TO_GROUP = {fc: group for group, classes in ROAD_GROUPS.items() for fc in classes}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def load_study_area() -> gpd.GeoSeries:
    if not BOUNDARY_FILE.exists():
        sys.exit(f"Missing {BOUNDARY_FILE.relative_to(ROOT)}. Run scripts/01_export_gee_layers.py first.")
    boundary = gpd.read_file(BOUNDARY_FILE)
    area = boundary.to_crs(METRIC_CRS).buffer(BORDER_BUFFER_M).to_crs("EPSG:4326")
    return gpd.GeoSeries([area.union_all()], crs="EPSG:4326")


def download(url: str, dest: Path) -> bool:
    """Download url to dest. Returns False if the server has no such file."""
    if dest.exists() and dest.stat().st_size >= MIN_VALID_BYTES:
        print(f"  already downloaded: {dest.name}")
        return True
    if dest.exists():
        dest.unlink()  # left over from a failed download
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    print(f"  trying {url}")
    with requests.get(url, stream=True, timeout=60) as r:
        if r.status_code == 404 or "text/html" in r.headers.get("content-type", ""):
            print("  not offered by Geofabrik")
            return False
        r.raise_for_status()
        total = int(r.headers.get("content-length", 0))
        done = 0
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(chunk_size=1 << 20):
                f.write(chunk)
                done += len(chunk)
                if total:
                    print(f"\r  {done / 1e6:,.0f} / {total / 1e6:,.0f} MB", end="", flush=True)
    print()
    if tmp.stat().st_size < MIN_VALID_BYTES:
        tmp.unlink()
        print("  download too small, ignoring it")
        return False
    tmp.replace(dest)
    return True


# ---------------------------------------------------------------------------
# Landslides
# ---------------------------------------------------------------------------
def _query_service(url: str) -> list[dict]:
    features: list[dict] = []
    offset, page = 0, 1000
    while True:
        params = {
            "where": "1=1",
            "geometry": ",".join(str(v) for v in BBOX),
            "geometryType": "esriGeometryEnvelope",
            "inSR": 4326,
            "spatialRel": "esriSpatialRelIntersects",
            "outFields": "*",
            "outSR": 4326,
            "f": "geojson",
            "resultOffset": offset,
            "resultRecordCount": page,
        }
        r = requests.get(url, params=params, timeout=60)
        r.raise_for_status()
        data = r.json()
        if "error" in data:
            raise RuntimeError(data["error"].get("message", "service error"))
        batch = data.get("features", [])
        features.extend(batch)
        if len(batch) < page:
            return features
        offset += page


def _load_local_landslides() -> gpd.GeoDataFrame | None:
    """Use a file you downloaded yourself and put in data/raw/landslides/."""
    folder = RAW_DIR / "landslides"
    if not folder.exists():
        return None
    for path in sorted(folder.iterdir()):
        suffix = path.suffix.lower()
        if suffix in (".geojson", ".gpkg", ".shp"):
            print(f"  using local file {path.relative_to(ROOT)}")
            return gpd.read_file(path).to_crs("EPSG:4326")
        if suffix == ".csv":
            print(f"  using local file {path.relative_to(ROOT)}")
            df = pd.read_csv(path, low_memory=False)
            cols = {c.lower(): c for c in df.columns}
            lat, lon = cols.get("latitude"), cols.get("longitude")
            if not lat or not lon:
                print("  that CSV has no latitude/longitude columns, skipping it")
                continue
            return gpd.GeoDataFrame(
                df, geometry=gpd.points_from_xy(df[lon], df[lat]), crs="EPSG:4326"
            )
    return None


def fetch_landslides(study_area: gpd.GeoSeries) -> None:
    print("\nLandslides (NASA COOLR)")
    gdf = None
    for url in COOLR_URLS:
        try:
            features = _query_service(url)
        except Exception as exc:  # try the next address
            print(f"  not available: {url.split('/services/')[1]} ({str(exc)[:60]})")
            continue
        if features:
            print(f"  fetched {len(features)} records from {url.split('/services/')[1]}")
            gdf = gpd.GeoDataFrame.from_features(features, crs="EPSG:4326")
            break

    if gdf is None:
        gdf = _load_local_landslides()

    if gdf is None:
        print(
            "  Could not get landslide records automatically.\n"
            "  Download them by hand instead (see the chat instructions), put the file in\n"
            f"  {(RAW_DIR / 'landslides').relative_to(ROOT)}\\ and run:\n"
            "      python scripts/02_fetch_vectors.py --skip-roads"
        )
        return

    gdf = gdf[gdf.within(study_area.iloc[0])].copy()

    for col in ("event_date", "submitted_date", "last_edited_date"):
        if col not in gdf.columns:
            continue
        if pd.api.types.is_numeric_dtype(gdf[col]):
            gdf[col] = pd.to_datetime(gdf[col], unit="ms", errors="coerce")
        else:
            gdf[col] = pd.to_datetime(gdf[col], errors="coerce", format="mixed")

    out = VECTOR_DIR / "landslides_nasa_coolr.geojson"
    gdf.to_file(out, driver="GeoJSON")

    print(f"  {len(gdf)} landslide reports inside Meghalaya")
    if "event_date" in gdf.columns and gdf["event_date"].notna().any():
        years = gdf["event_date"].dt.year
        print(f"  years covered: {int(years.min())} - {int(years.max())}")
    for col in ("landslide_category", "location_accuracy"):
        if col in gdf.columns:
            counts = gdf[col].fillna("unknown").value_counts().head(6)
            print(f"  by {col}: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
    print(f"  saved {out.relative_to(ROOT)}")


# ---------------------------------------------------------------------------
# Roads
# ---------------------------------------------------------------------------
def _read_roads_gpkg_zip(zip_path: Path) -> gpd.GeoDataFrame:
    with zipfile.ZipFile(zip_path) as z:
        members = [m for m in z.namelist() if m.lower().endswith(".gpkg")]
    if not members:
        raise RuntimeError(f"no .gpkg inside {zip_path.name}")
    vsi = f"/vsizip/{zip_path.as_posix()}/{members[0]}"
    layers = pyogrio.list_layers(vsi)
    names = [str(name) for name, _ in layers]
    road_layers = [n for n in names if "road" in n.lower()]
    if not road_layers:
        raise RuntimeError(f"no roads layer found; layers are: {', '.join(names)}")
    print(f"  reading layer '{road_layers[0]}' (this can take a minute)...")
    return gpd.read_file(vsi, layer=road_layers[0], bbox=BBOX)


def _read_roads_pbf(pbf_path: Path) -> gpd.GeoDataFrame:
    print("  reading lines from the .osm.pbf (this can take a few minutes)...")
    lines = gpd.read_file(pbf_path, layer="lines", bbox=BBOX)
    return lines[lines["highway"].notna()].copy()


def fetch_roads(study_area: gpd.GeoSeries) -> None:
    print("\nRoads (OpenStreetMap via Geofabrik)")
    roads = None
    for url, filename in ROAD_SOURCES:
        path = DOWNLOAD_DIR / filename
        if not download(url, path):
            continue
        roads = _read_roads_gpkg_zip(path) if filename.endswith(".zip") else _read_roads_pbf(path)
        break

    if roads is None:
        print(
            "  Could not download roads. In your browser, open\n"
            "  https://download.geofabrik.de/asia/india.html, download the North-Eastern Zone\n"
            "  .osm.pbf, put it in data\\raw\\downloads\\ and run this script again."
        )
        return

    # The GeoPackage calls the road type "fclass"; the raw OSM file calls it "highway".
    if "fclass" not in roads.columns and "highway" in roads.columns:
        roads = roads.rename(columns={"highway": "fclass"})
    roads = roads[roads["fclass"].isin(FCLASS_TO_GROUP)].copy()
    roads["road_group"] = roads["fclass"].map(FCLASS_TO_GROUP)
    roads = gpd.clip(roads, study_area)
    keep = [c for c in ("osm_id", "name", "ref", "fclass", "road_group") if c in roads.columns]
    roads = roads[keep + ["geometry"]]

    out = VECTOR_DIR / "roads_osm.gpkg"
    roads.to_file(out, layer="roads", driver="GPKG")

    lengths = roads.to_crs(METRIC_CRS).length.groupby(roads["road_group"]).sum() / 1000
    print(f"  {len(roads):,} road segments kept")
    for group in ROAD_GROUPS:
        if group in lengths:
            print(f"  {group:<8} {lengths[group]:>10,.0f} km")
    print(f"  saved {out.relative_to(ROOT)}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch roads and landslide records for Meghalaya.")
    parser.add_argument("--skip-roads", action="store_true")
    parser.add_argument("--skip-landslides", action="store_true")
    args = parser.parse_args()

    VECTOR_DIR.mkdir(parents=True, exist_ok=True)
    study_area = load_study_area()

    if not args.skip_landslides:
        fetch_landslides(study_area)
    if not args.skip_roads:
        fetch_roads(study_area)

    print("\nDone.")


if __name__ == "__main__":
    main()