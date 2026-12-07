"""
Geo Oracle - Step 05: download before/after satellite snapshots for each candidate.

For every candidate this saves two small Sentinel-2 true-colour images from the
candidate's own year:
    before  = median of March-May   (pre-monsoon)
    after   = median of October-December (post-monsoon)
plus a manifest with the candidate's outline, so the labelling app (step 06)
can draw it on top of both images and on today's high-resolution imagery.

Order: candidates near a NASA report first, then a random sample of the rest.
Already-downloaded snapshots are skipped, so you can stop and re-run any time.

Output:
    data/review/snapshots/<cand_id>_before.png
    data/review/snapshots/<cand_id>_after.png
    data/review/snapshots/manifest.json

Usage (inside the activated .venv):
    python scripts/05_export_snapshots.py               # first 400 candidates
    python scripts/05_export_snapshots.py --limit 800
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import ee
import geopandas as gpd
import pandas as pd
import requests
from shapely.geometry import MultiPolygon, Polygon

PROJECT_ID = "geo-oracle-gideon"
ROOT = Path(__file__).resolve().parents[1]
REVIEW_FILE = ROOT / "data" / "review" / "candidates_review.gpkg"
SNAP_DIR = ROOT / "data" / "review" / "snapshots"
MANIFEST = SNAP_DIR / "manifest.json"

HALF_SIZE_M = 350  # each snapshot covers 700 m x 700 m around the candidate
WIDTH_PX = 420
RANDOM_SEED = 42
SEASONS = {"before": ("03-01", "06-01", 0), "after": ("10-01", "01-01", 1)}


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------
def bbox_around(lon: float, lat: float) -> tuple[float, float, float, float]:
    dlat = HALF_SIZE_M / 111_320
    dlon = HALF_SIZE_M / (111_320 * math.cos(math.radians(lat)))
    return (lon - dlon, lat - dlat, lon + dlon, lat + dlat)


def image_size(bbox: tuple[float, float, float, float]) -> tuple[int, int]:
    w, s, e, n = bbox
    height = round(WIDTH_PX * (n - s) / (e - w))
    return WIDTH_PX, height


def outline_rings(geom) -> list[list[list[float]]]:
    polys = list(geom.geoms) if isinstance(geom, MultiPolygon) else [geom]
    rings = []
    for poly in polys:
        if isinstance(poly, Polygon):
            rings.append([[round(x, 6), round(y, 6)] for x, y in poly.exterior.coords])
    return rings


# ---------------------------------------------------------------------------
# Earth Engine
# ---------------------------------------------------------------------------
def _mask_s2_clouds(img: ee.Image) -> ee.Image:
    scl = img.select("SCL")
    clear = scl.neq(3).And(scl.neq(8)).And(scl.neq(9)).And(scl.neq(10)).And(scl.neq(11))
    return img.updateMask(clear)


def snapshot_url(year: int, season: str, bbox, size) -> str:
    start, end, end_year_offset = SEASONS[season]
    region = ee.Geometry.Rectangle(list(bbox), "EPSG:4326", False)
    composite = (
        ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED")
        .filterBounds(region)
        .filterDate(f"{year}-{start}", f"{year + end_year_offset}-{end}")
        .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", 60))
        .map(_mask_s2_clouds)
        .median()
    )
    visual = composite.visualize(bands=["B4", "B3", "B2"], min=0, max=2800, gamma=1.3)
    return visual.getThumbURL(
        {"region": region, "dimensions": f"{size[0]}x{size[1]}", "crs": "EPSG:4326", "format": "png"}
    )


def download_snapshot(cand: dict, season: str) -> str:
    path = SNAP_DIR / f"{cand['cand_id']}_{season}.png"
    if path.exists() and path.stat().st_size > 0:
        return "skipped"
    for attempt in range(3):
        try:
            url = snapshot_url(cand["year"], season, cand["bbox"], cand["size"])
            r = requests.get(url, timeout=120)
            r.raise_for_status()
            path.write_bytes(r.content)
            return "saved"
        except Exception as exc:  # Earth Engine sometimes rate-limits; wait and retry
            if attempt == 2:
                return f"failed: {str(exc)[:80]}"
            time.sleep(5 * (attempt + 1))
    return "failed"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def choose_candidates(limit: int) -> list[dict]:
    if not REVIEW_FILE.exists():
        sys.exit(f"Missing {REVIEW_FILE.relative_to(ROOT)}. Run scripts/04_prepare_review.py first.")
    gdf = gpd.read_file(REVIEW_FILE, layer="candidates").to_crs("EPSG:4326")

    near = gdf[gdf["near_nasa_report"].astype(bool)] if "near_nasa_report" in gdf else gdf.iloc[0:0]
    rest = gdf.drop(near.index).sample(frac=1, random_state=RANDOM_SEED)
    ordered = gpd.GeoDataFrame(
        pd.concat([near.sample(frac=1, random_state=RANDOM_SEED), rest]), crs=gdf.crs
    ).head(limit)

    candidates = []
    for _, row in ordered.iterrows():
        bbox = bbox_around(float(row["lon"]), float(row["lat"]))
        candidates.append(
            {
                "cand_id": row["cand_id"],
                "year": int(row["year"]),
                "bbox": [round(v, 6) for v in bbox],
                "size": list(image_size(bbox)),
                "rings": outline_rings(row.geometry),
                "area_m2": float(row.get("area_m2", 0) or 0),
                "slope_deg": float(row.get("slope_deg", 0) or 0),
                "dndvi": float(row.get("dndvi", 0) or 0),
                "road_dist_m": float(row.get("road_dist_m", 0) or 0),
                "near_nasa_report": bool(row.get("near_nasa_report", False)),
                "lon": float(row["lon"]),
                "lat": float(row["lat"]),
            }
        )
    return candidates


def main() -> None:
    parser = argparse.ArgumentParser(description="Download before/after snapshots per candidate.")
    parser.add_argument("--limit", type=int, default=400, help="how many candidates to prepare")
    parser.add_argument("--workers", type=int, default=6, help="parallel downloads")
    args = parser.parse_args()

    candidates = choose_candidates(args.limit)
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(json.dumps(candidates), encoding="utf-8")
    print(f"Manifest written for {len(candidates)} candidates.")

    ee.Initialize(project=PROJECT_ID)
    print("Connected to Earth Engine. Downloading snapshots (Ctrl+C to stop; re-run to resume)...")

    jobs = [(c, s) for c in candidates for s in SEASONS]
    counts = {"saved": 0, "skipped": 0, "failed": 0}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(download_snapshot, c, s): (c["cand_id"], s) for c, s in jobs}
        for i, fut in enumerate(as_completed(futures), start=1):
            result = fut.result()
            key = "failed" if result.startswith("failed") else result
            counts[key] += 1
            if key == "failed":
                cid, season = futures[fut]
                print(f"  {cid} {season}: {result}")
            if i % 20 == 0 or i == len(jobs):
                print(f"  {i}/{len(jobs)} images  (saved {counts['saved']}, "
                      f"skipped {counts['skipped']}, failed {counts['failed']})")

    print("\nDone. Next: python scripts/06_label_app.py")


if __name__ == "__main__":
    main()
