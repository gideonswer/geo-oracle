"""
Geo Oracle - Step 03: find candidate landslide scars with satellite change detection.

Idea
----
A fresh landslide strips the vegetation off a slope. On Sentinel-2 images that
shows up as a place that was green before the monsoon and bare after it.
For each monsoon (2019-2024 by default) this script, running on Earth Engine:

  1. builds a cloud-free pre-monsoon image (Mar-May) and post-monsoon image (Oct-Dec)
  2. computes NDVI for both and the drop between them (dNDVI = pre - post)
  3. keeps pixels that were vegetated before, bare after, and dropped sharply
  4. removes flat ground, farmland, towns, water and wetlands
  5. removes specks smaller than MIN_PIXELS and blobs bigger than MAX_AREA_M2
  6. turns what is left into polygons, with stats for each one

The result is a set of CANDIDATES, not confirmed landslides. Quarries, coal pits,
new fields and road works will also appear; you confirm or reject each one by eye
in the next step.

Output: one GeoJSON per year in Google Drive > geo_oracle_exports, named
scar_candidates_<year>.geojson. Download them into data/raw/candidates/.

Usage (inside the activated .venv):
    python scripts/03_detect_scar_candidates.py --wait
    python scripts/03_detect_scar_candidates.py --years 2022 2023 --wait
"""

from __future__ import annotations

import argparse
import time

import ee

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
PROJECT_ID = "geo-oracle-gideon"
DRIVE_FOLDER = "geo_oracle_exports"
CRS = "EPSG:32646"
SCALE = 10  # Sentinel-2 resolution in metres
DEFAULT_YEARS = [2019, 2020, 2021, 2022, 2023, 2024]

# Change-detection thresholds. These are starting values; we tune them after
# looking at the first batch of candidates.
PRE_NDVI_MIN = 0.50  # clearly vegetated before the monsoon
POST_NDVI_MAX = 0.30  # clearly bare after the monsoon
DNDVI_MIN = 0.30  # NDVI dropped by at least this much
SLOPE_MIN_DEG = 15  # landslides need a slope
MIN_PIXELS = 5  # at 10 m, 5 pixels = 500 m2
MAX_AREA_M2 = 200_000  # bigger than 20 ha is almost always mining or clearing

# ESA WorldCover classes to exclude: cropland, built-up, water, wetland, mangrove
EXCLUDED_LANDCOVER = [40, 50, 80, 90, 95]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def study_area() -> ee.Geometry:
    state = ee.FeatureCollection("FAO/GAUL/2015/level1").filter(
        ee.Filter.eq("ADM1_NAME", "Meghalaya")
    )
    return state.geometry().simplify(100)


def _mask_s2_clouds(img: ee.Image) -> ee.Image:
    scl = img.select("SCL")
    clear = scl.neq(3).And(scl.neq(8)).And(scl.neq(9)).And(scl.neq(10)).And(scl.neq(11))
    return img.updateMask(clear)


def seasonal_ndvi(region: ee.Geometry, start: str, end: str) -> ee.Image:
    composite = (
        ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED")
        .filterBounds(region)
        .filterDate(start, end)
        .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", 60))
        .map(_mask_s2_clouds)
        .median()
    )
    return composite.normalizedDifference(["B8", "B4"])


def slope_degrees(region: ee.Geometry) -> ee.Image:
    dem = (
        ee.ImageCollection("COPERNICUS/DEM/GLO30")
        .filterBounds(region)
        .select("DEM")
        .mosaic()
        .setDefaultProjection(crs="EPSG:4326", scale=30)
    )
    return ee.Terrain.slope(dem)


def allowed_landcover() -> ee.Image:
    lc = ee.ImageCollection("ESA/WorldCover/v200").first().select("Map")
    allowed = ee.Image(1)
    for cls in EXCLUDED_LANDCOVER:
        allowed = allowed.And(lc.neq(cls))
    return allowed


def candidates_for_year(year: int, region: ee.Geometry) -> ee.FeatureCollection:
    pre = seasonal_ndvi(region, f"{year}-03-01", f"{year}-06-01")
    post = seasonal_ndvi(region, f"{year}-10-01", f"{year + 1}-01-01")
    dndvi = pre.subtract(post)
    slope = slope_degrees(region)

    change = (
        pre.gt(PRE_NDVI_MIN)
        .And(post.lt(POST_NDVI_MAX))
        .And(dndvi.gt(DNDVI_MIN))
        .And(slope.gt(SLOPE_MIN_DEG))
        .And(allowed_landcover())
        .selfMask()
        .clip(region)
    )
    blob_size = change.connectedPixelCount(maxSize=256, eightConnected=True)
    change = change.updateMask(blob_size.gte(MIN_PIXELS))

    polygons = change.toInt().reduceToVectors(
        geometry=region.bounds(),
        scale=SCALE,
        crs=CRS,
        geometryType="polygon",
        eightConnected=True,
        labelProperty="flag",
        maxPixels=int(1e10),
        tileScale=4,
    )

    stats_image = ee.Image.cat(
        [
            dndvi.rename("dndvi"),
            pre.rename("ndvi_pre"),
            post.rename("ndvi_post"),
            slope.rename("slope_deg"),
        ]
    )
    polygons = stats_image.reduceRegions(
        collection=polygons, reducer=ee.Reducer.mean(), scale=SCALE, tileScale=4
    )

    def describe(f):
        geom = f.geometry()
        centre = geom.centroid(1).coordinates()
        return f.set(
            {
                "year": year,
                "area_m2": geom.area(1),
                "lon": centre.get(0),
                "lat": centre.get(1),
            }
        )

    return polygons.map(describe).filter(ee.Filter.lte("area_m2", MAX_AREA_M2))


def watch(tasks: list[ee.batch.Task]) -> None:
    print("\nWatching tasks (Ctrl+C stops watching; the exports keep running).")
    pending = {t.status()["description"]: t for t in tasks}
    while pending:
        time.sleep(30)
        for name, task in list(pending.items()):
            status = task.status()
            state = status["state"]
            if state in ("COMPLETED", "FAILED", "CANCELLED"):
                extra = f" - {status.get('error_message', '')}" if state == "FAILED" else ""
                print(f"  {name}: {state}{extra}")
                del pending[name]
        if pending:
            print(f"  still running: {', '.join(pending)}")
    print("All tasks finished. Download them from Google Drive > geo_oracle_exports.")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(description="Detect candidate landslide scars.")
    parser.add_argument("--years", type=int, nargs="+", default=DEFAULT_YEARS)
    parser.add_argument("--wait", action="store_true", help="watch the tasks until they finish")
    args = parser.parse_args()

    ee.Initialize(project=PROJECT_ID)
    print("Connected to Earth Engine.")
    region = study_area()

    tasks = []
    for year in args.years:
        name = f"scar_candidates_{year}"
        task = ee.batch.Export.table.toDrive(
            collection=candidates_for_year(year, region),
            description=name,
            folder=DRIVE_FOLDER,
            fileNamePrefix=name,
            fileFormat="GeoJSON",
        )
        task.start()
        tasks.append(task)
        print(f"  started {name}")

    print(f"\n{len(tasks)} export tasks started.")
    print("Track them at https://code.earthengine.google.com/tasks?project=" + PROJECT_ID)

    if args.wait:
        watch(tasks)


if __name__ == "__main__":
    main()