"""
Geo Oracle - Step 04: summarise the scar candidates and prepare them for review in QGIS.

Reads every data/raw/candidates/scar_candidates_*.geojson from step 03, gives each
candidate a stable id, adds a few helpful columns, and writes one review file:

    data/review/candidates_review.gpkg
        layer "candidates"  - the candidate polygons
        layer "points"      - one point per candidate (easier to click through)

Columns you fill in while reviewing (in QGIS):
    label   - "yes" (landslide), "no" (not a landslide) or "unsure"
    notes   - anything worth remembering, e.g. "quarry", "road cut", "cloud shadow"

Running this script again keeps any labels you have already entered.

Usage (inside the activated .venv):
    python scripts/04_prepare_review.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import geopandas as gpd
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
CANDIDATE_DIR = ROOT / "data" / "raw" / "candidates"
VECTOR_DIR = ROOT / "data" / "raw" / "vector"
REVIEW_FILE = ROOT / "data" / "review" / "candidates_review.gpkg"
METRIC_CRS = "EPSG:32646"
NEAR_REPORT_M = 3000  # candidates this close to a NASA report get flagged


def load_candidates() -> gpd.GeoDataFrame:
    files = sorted(CANDIDATE_DIR.glob("scar_candidates_*.geojson"))
    if not files:
        sys.exit(
            f"No candidate files in {CANDIDATE_DIR.relative_to(ROOT)}. Download "
            "scar_candidates_<year>.geojson from Google Drive > geo_oracle_exports first."
        )
    parts = []
    for path in files:
        gdf = gpd.read_file(path)
        print(f"  {path.name}: {len(gdf):,} candidates")
        parts.append(gdf)
    gdf = gpd.GeoDataFrame(pd.concat(parts, ignore_index=True), crs=parts[0].crs)
    return gdf.to_crs("EPSG:4326")


def add_ids(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    # Stable id: year plus rounded centre position, so re-exports map to the same id.
    gdf = gdf.copy()
    gdf["year"] = gdf["year"].astype(int)
    gdf["cand_id"] = (
        gdf["year"].astype(str)
        + "_"
        + gdf["lat"].round(5).map(lambda v: f"{v:.5f}")
        + "_"
        + gdf["lon"].round(5).map(lambda v: f"{v:.5f}")
    )
    return gdf.drop_duplicates("cand_id").sort_values(["year", "lat", "lon"]).reset_index(drop=True)


def add_context(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    metric = gdf.to_crs(METRIC_CRS)
    centres = metric.geometry.centroid

    roads_file = VECTOR_DIR / "roads_osm.gpkg"
    if roads_file.exists():
        roads = gpd.read_file(roads_file, layer="roads").to_crs(METRIC_CRS)
        nearest = gpd.sjoin_nearest(
            gpd.GeoDataFrame(geometry=centres, crs=METRIC_CRS), roads[["geometry"]],
            distance_col="dist", how="left",
        )
        gdf["road_dist_m"] = nearest.groupby(level=0)["dist"].min().round(0).values

    reports_file = VECTOR_DIR / "landslides_nasa_coolr.geojson"
    if reports_file.exists():
        reports = gpd.read_file(reports_file).to_crs(METRIC_CRS)
        nearest = gpd.sjoin_nearest(
            gpd.GeoDataFrame(geometry=centres, crs=METRIC_CRS), reports[["geometry"]],
            distance_col="dist", how="left",
        )
        dist = nearest.groupby(level=0)["dist"].min().values
        gdf["near_nasa_report"] = dist <= NEAR_REPORT_M

    for col in ("area_m2", "dndvi", "ndvi_pre", "ndvi_post", "slope_deg"):
        if col in gdf.columns:
            gdf[col] = gdf[col].astype(float).round(3 if "ndvi" in col else 1)
    return gdf


def keep_existing_labels(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    gdf["label"] = ""
    gdf["notes"] = ""
    if not REVIEW_FILE.exists():
        return gdf
    # Labels may have been typed into either layer; take whichever is filled in.
    frames = []
    for layer in ("candidates", "points"):
        try:
            frames.append(gpd.read_file(REVIEW_FILE, layer=layer)[["cand_id", "label", "notes"]])
        except Exception:
            continue
    if not frames:
        return gdf
    old = pd.concat(frames).fillna("")
    old = old.sort_values("label", ascending=False).drop_duplicates("cand_id").set_index("cand_id")
    matched = gdf["cand_id"].isin(old.index)
    gdf.loc[matched, "label"] = gdf.loc[matched, "cand_id"].map(old["label"])
    gdf.loc[matched, "notes"] = gdf.loc[matched, "cand_id"].map(old["notes"])
    done = (gdf["label"] != "").sum()
    print(f"  kept {done:,} labels from the previous review file")
    return gdf


def summarise(gdf: gpd.GeoDataFrame) -> None:
    print(f"\n{len(gdf):,} candidates in total")
    print(gdf.groupby("year").size().rename("count").to_string())
    print("\nArea (m2):  " + _quartiles(gdf["area_m2"]))
    print("Slope (deg): " + _quartiles(gdf["slope_deg"]))
    print("NDVI drop:   " + _quartiles(gdf["dndvi"], 2))
    if "road_dist_m" in gdf:
        print("Road dist (m): " + _quartiles(gdf["road_dist_m"]))
    if "near_nasa_report" in gdf:
        print(f"Within {NEAR_REPORT_M / 1000:.0f} km of a NASA report: {int(gdf['near_nasa_report'].sum()):,}")


def _quartiles(s: pd.Series, decimals: int = 1) -> str:
    q = s.quantile([0.1, 0.5, 0.9])
    return f"10% {q[0.1]:,.{decimals}f} | median {q[0.5]:,.{decimals}f} | 90% {q[0.9]:,.{decimals}f}"


def main() -> None:
    print("Reading candidates...")
    gdf = add_ids(load_candidates())
    gdf = add_context(gdf)
    gdf = keep_existing_labels(gdf)
    summarise(gdf)

    columns = [c for c in (
        "cand_id", "year", "label", "notes", "area_m2", "slope_deg", "dndvi",
        "ndvi_pre", "ndvi_post", "road_dist_m", "near_nasa_report", "lon", "lat",
    ) if c in gdf.columns]
    gdf = gdf[columns + ["geometry"]]

    REVIEW_FILE.parent.mkdir(parents=True, exist_ok=True)
    gdf.to_file(REVIEW_FILE, layer="candidates", driver="GPKG")
    points = gdf.copy()
    points["geometry"] = gpd.points_from_xy(points["lon"], points["lat"], crs="EPSG:4326")
    points.to_file(REVIEW_FILE, layer="points", driver="GPKG")
    print(f"\nSaved {REVIEW_FILE.relative_to(ROOT)} (layers: candidates, points)")


if __name__ == "__main__":
    main()