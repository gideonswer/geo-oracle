"""
Geo Oracle - Step 01: export Meghalaya base layers from Google Earth Engine.

What this does
--------------
1. Saves the Meghalaya state boundary and district boundaries (FAO GAUL 2015)
   as GeoJSON in data/raw/vector/.
2. Starts Earth Engine export tasks that write GeoTIFFs to your Google Drive,
   in a folder called "geo_oracle_exports":
     - dem_30m            Copernicus GLO-30 elevation (metres, int16)
     - slope_30m          slope in tenths of a degree (int16, 215 = 21.5 deg)
     - aspect_30m         aspect in degrees, 0-360 (int16)
     - landcover_30m      ESA WorldCover 2021 classes (uint8)
     - ndvi_30m           Sentinel-2 dry-season NDVI x 10000 (int16)
     - rainfall_stats_5km CHIRPS long-term rainfall statistics (float32, 4 bands)
   and one CSV table:
     - rainfall_by_district_yearly   per-district rainfall stats for every year

Nodata values: -9999 for dem/slope/aspect, -32768 for ndvi, 0 for landcover.

Usage (inside the activated .venv):
    python scripts/01_export_gee_layers.py            # start the exports
    python scripts/01_export_gee_layers.py --wait     # start and watch progress

When the tasks finish, download the files from Google Drive into
data/raw/gee/ in this project.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import ee

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
PROJECT_ID = "geo-oracle-gideon"
DRIVE_FOLDER = "geo_oracle_exports"
CRS = "EPSG:32646"  # UTM zone 46N, metres. Covers almost all of Meghalaya.
SCALE = 30  # metres per pixel for terrain and land layers
RAIN_SCALE = 5000  # CHIRPS is ~5.5 km, so we keep it near native resolution
RAIN_FIRST_YEAR = 1991
RAIN_LAST_YEAR = 2024
HEAVY_RAIN_MM = 100  # a "heavy rain day" is >= 100 mm in 24 hours

ROOT = Path(__file__).resolve().parents[1]
VECTOR_DIR = ROOT / "data" / "raw" / "vector"


# ---------------------------------------------------------------------------
# Area of interest
# ---------------------------------------------------------------------------
def get_boundaries() -> tuple[ee.FeatureCollection, ee.FeatureCollection]:
    state = ee.FeatureCollection("FAO/GAUL/2015/level1").filter(
        ee.Filter.eq("ADM1_NAME", "Meghalaya")
    )
    districts = ee.FeatureCollection("FAO/GAUL/2015/level2").filter(
        ee.Filter.eq("ADM1_NAME", "Meghalaya")
    )
    return state, districts


def save_vectors(state: ee.FeatureCollection, districts: ee.FeatureCollection) -> None:
    VECTOR_DIR.mkdir(parents=True, exist_ok=True)
    for name, fc in [("meghalaya_boundary", state), ("meghalaya_districts", districts)]:
        path = VECTOR_DIR / f"{name}.geojson"
        path.write_text(json.dumps(fc.getInfo()), encoding="utf-8")
        print(f"  saved {path.relative_to(ROOT)}")


# ---------------------------------------------------------------------------
# Layers
# ---------------------------------------------------------------------------
def terrain_layers(region: ee.Geometry) -> dict[str, ee.Image]:
    dem = (
        ee.ImageCollection("COPERNICUS/DEM/GLO30")
        .filterBounds(region)
        .select("DEM")
        .mosaic()
        .setDefaultProjection(crs="EPSG:4326", scale=30)
    )
    slope = ee.Terrain.slope(dem)
    aspect = ee.Terrain.aspect(dem)
    return {
        "dem_30m": dem.round().toInt16().unmask(-9999),
        "slope_30m": slope.multiply(10).round().toInt16().unmask(-9999),
        "aspect_30m": aspect.round().toInt16().unmask(-9999),
    }


def landcover_layer() -> ee.Image:
    return ee.ImageCollection("ESA/WorldCover/v200").first().select("Map").toUint8().unmask(0)


def _mask_s2_clouds(img: ee.Image) -> ee.Image:
    # Scene Classification Layer: drop cloud shadow (3), clouds (8, 9), cirrus (10), snow (11)
    scl = img.select("SCL")
    clear = scl.neq(3).And(scl.neq(8)).And(scl.neq(9)).And(scl.neq(10)).And(scl.neq(11))
    return img.updateMask(clear)


def ndvi_layer(region: ee.Geometry) -> ee.Image:
    # Dry season (Nov-Mar) has the fewest clouds over Meghalaya.
    s2 = (
        ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED")
        .filterBounds(region)
        .filterDate("2023-11-01", "2024-04-01")
        .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", 40))
        .map(_mask_s2_clouds)
    )
    ndvi = s2.median().normalizedDifference(["B8", "B4"])
    return ndvi.multiply(10000).round().toInt16().unmask(-32768)


def yearly_rainfall() -> ee.ImageCollection:
    chirps = ee.ImageCollection("UCSB-CHG/CHIRPS/DAILY").select("precipitation")

    def one_year(y):
        y = ee.Number(y)
        start = ee.Date.fromYMD(y, 1, 1)
        year_days = chirps.filterDate(start, start.advance(1, "year"))
        monsoon_days = chirps.filterDate(ee.Date.fromYMD(y, 6, 1), ee.Date.fromYMD(y, 10, 1))
        annual = year_days.sum().rename("annual_mm")
        monsoon = monsoon_days.sum().rename("monsoon_mm")
        heavy = year_days.map(lambda d: d.gte(HEAVY_RAIN_MM)).sum().rename("heavy_days")
        max_day = year_days.max().rename("max_1day_mm")
        return annual.addBands([monsoon, heavy, max_day]).set("year", y)

    years = ee.List.sequence(RAIN_FIRST_YEAR, RAIN_LAST_YEAR)
    return ee.ImageCollection.fromImages(years.map(one_year))


# ---------------------------------------------------------------------------
# Export helpers
# ---------------------------------------------------------------------------
def export_image(img: ee.Image, name: str, clip_geom: ee.Geometry, scale: int) -> ee.batch.Task:
    task = ee.batch.Export.image.toDrive(
        image=img.clip(clip_geom),
        description=name,
        folder=DRIVE_FOLDER,
        fileNamePrefix=name,
        region=clip_geom.bounds(),
        scale=scale,
        crs=CRS,
        maxPixels=int(1e10),
        fileFormat="GeoTIFF",
        formatOptions={"cloudOptimized": True},
    )
    task.start()
    print(f"  started {name}")
    return task


def export_table(fc: ee.FeatureCollection, name: str, selectors: list[str]) -> ee.batch.Task:
    task = ee.batch.Export.table.toDrive(
        collection=fc,
        description=name,
        folder=DRIVE_FOLDER,
        fileNamePrefix=name,
        fileFormat="CSV",
        selectors=selectors,
    )
    task.start()
    print(f"  started {name}")
    return task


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
    parser = argparse.ArgumentParser(description="Export Meghalaya layers from Earth Engine.")
    parser.add_argument("--wait", action="store_true", help="watch the tasks until they finish")
    args = parser.parse_args()

    ee.Initialize(project=PROJECT_ID)
    print("Connected to Earth Engine.")

    state, districts = get_boundaries()
    print("\nSaving boundaries...")
    save_vectors(state, districts)

    # Clip to the state plus a 2 km buffer so slope is correct at the border.
    aoi = state.geometry().simplify(100).buffer(2000)

    print("\nStarting exports to Google Drive...")
    tasks: list[ee.batch.Task] = []
    for name, img in terrain_layers(aoi).items():
        tasks.append(export_image(img, name, aoi, SCALE))
    tasks.append(export_image(landcover_layer(), "landcover_30m", aoi, SCALE))
    tasks.append(export_image(ndvi_layer(aoi), "ndvi_30m", aoi, SCALE))

    rain_years = yearly_rainfall()
    rain_stats = rain_years.mean().toFloat()
    tasks.append(export_image(rain_stats, "rainfall_stats_5km", aoi, RAIN_SCALE))

    def district_rows(img):
        rows = img.reduceRegions(collection=districts, reducer=ee.Reducer.mean(), scale=RAIN_SCALE)
        return rows.map(lambda f: f.set("year", img.get("year")))

    rain_table = rain_years.map(district_rows).flatten()
    tasks.append(
        export_table(
            rain_table,
            "rainfall_by_district_yearly",
            ["ADM2_NAME", "year", "annual_mm", "monsoon_mm", "heavy_days", "max_1day_mm"],
        )
    )

    print(f"\n{len(tasks)} export tasks started.")
    print("Track them at https://code.earthengine.google.com/tasks")

    if args.wait:
        watch(tasks)


if __name__ == "__main__":
    main()