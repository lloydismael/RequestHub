"""Synthetic offline location tests and fixtures shared with Chromium tests."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import sqlite3
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path

from django.test import SimpleTestCase, override_settings
from PIL import Image

from . import offline_location

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "build_sign_in_places.py"
TILE_SIZE = 256

PLACE_ATTRIBUTION = "Synthetic place data"
MAP_ATTRIBUTION = "Synthetic tiles"
PLACE_VERSION = "fixture-1"
MAP_VERSION = "2026.12"


def square_ring(min_lon, min_lat, max_lon, max_lat):
    """Closed square ring in WGS84 longitude/latitude."""
    return [
        [min_lon, min_lat],
        [max_lon, min_lat],
        [max_lon, max_lat],
        [min_lon, max_lat],
        [min_lon, min_lat],
    ]


def place_feature(name, geometry, *, province="", region="", country="Philippines"):
    """Build one synthetic place row description.

    ``geometry`` is a GeoJSON geometry dict (Polygon or MultiPolygon).
    """
    return {
        "name": name,
        "province": province,
        "region": region,
        "country": country,
        "geometry": geometry,
    }


def polygon(min_lon, min_lat, max_lon, max_lat, *, holes=()):
    return {
        "type": "Polygon",
        "coordinates": [square_ring(min_lon, min_lat, max_lon, max_lat), *holes],
    }


def multipolygon(*polygons):
    return {
        "type": "MultiPolygon",
        "coordinates": [poly["coordinates"] for poly in polygons],
    }


def _geometry_bounds(geometry):
    if isinstance(geometry, str):
        return -180.0, -90.0, 180.0, 90.0
    if geometry["type"] == "Polygon":
        polygons = [geometry["coordinates"]]
    else:
        polygons = geometry["coordinates"]
    min_lon = min_lat = math.inf
    max_lon = max_lat = -math.inf
    for polygon_rings in polygons:
        for ring in polygon_rings:
            for longitude, latitude in ring:
                min_lon = min(min_lon, longitude)
                min_lat = min(min_lat, latitude)
                max_lon = max(max_lon, longitude)
                max_lat = max(max_lat, latitude)
    return min_lon, min_lat, max_lon, max_lat


def build_place_database(
    path,
    features,
    *,
    version=PLACE_VERSION,
    attribution=PLACE_ATTRIBUTION,
    schema=offline_location.SCHEMA_VERSION,
    source_sha256="0" * 64,
    include_meta=True,
):
    """Create a ``sign-in-places/1`` SQLite fixture at ``path``."""
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE pack_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE places (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                province TEXT,
                region TEXT,
                country TEXT NOT NULL,
                min_lon REAL NOT NULL,
                min_lat REAL NOT NULL,
                max_lon REAL NOT NULL,
                max_lat REAL NOT NULL,
                geometry TEXT NOT NULL
            );
            CREATE INDEX places_bbox ON places (min_lon, max_lon, min_lat, max_lat);
            """
        )
        if include_meta:
            meta = {
                "schema": schema,
                "version": version,
                "attribution": attribution,
                "country": "Philippines",
                "source_sha256": source_sha256,
                "feature_count": str(len(features)),
                "bounds": "-180,-90,180,90",
            }
            connection.executemany(
                "INSERT INTO pack_meta (key, value) VALUES (?, ?)",
                sorted(meta.items()),
            )
        rows = []
        for index, feature in enumerate(features):
            min_lon, min_lat, max_lon, max_lat = _geometry_bounds(feature["geometry"])
            geometry = feature["geometry"]
            if isinstance(geometry, str):
                payload = geometry
            else:
                payload = json.dumps(geometry, separators=(",", ":"))
            rows.append(
                (
                    feature["name"],
                    feature.get("province") or "",
                    feature.get("region") or "",
                    feature.get("country") or "Philippines",
                    min_lon,
                    min_lat,
                    max_lon,
                    max_lat,
                    payload,
                )
            )
        connection.executemany(
            "INSERT INTO places (name, province, region, country, min_lon, min_lat, max_lon, max_lat, geometry) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        connection.commit()
    finally:
        connection.close()
    return Path(path)


_TILE_CACHE = {}


def solid_png(colour=(255, 255, 255)):
    """Opaque 256-pixel PNG tile bytes, cached per colour."""
    key = tuple(colour)
    cached = _TILE_CACHE.get(key)
    if cached is None:
        buffer = BytesIO()
        Image.new("RGB", (TILE_SIZE, TILE_SIZE), key).save(buffer, format="PNG")
        cached = buffer.getvalue()
        _TILE_CACHE[key] = cached
    return cached


def build_mbtiles(path, tiles, metadata=None):
    """Create an MBTiles fixture from ``{(zoom, column, tms_row): png_bytes}``."""
    metadata = {
        "format": "png",
        "name": "Synthetic map",
        "version": MAP_VERSION,
        "attribution": MAP_ATTRIBUTION,
        **(metadata or {}),
    }
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE metadata (name TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE tiles (
                zoom_level INTEGER,
                tile_column INTEGER,
                tile_row INTEGER,
                tile_data BLOB
            );
            """
        )
        connection.executemany(
            "INSERT INTO metadata (name, value) VALUES (?, ?)",
            sorted(metadata.items()),
        )
        connection.executemany(
            "INSERT INTO tiles (zoom_level, tile_column, tile_row, tile_data) VALUES (?, ?, ?, ?)",
            [
                (zoom, column, row, data)
                for (zoom, column, row), data in sorted(tiles.items())
            ],
        )
        connection.commit()
    finally:
        connection.close()
    return Path(path)


def world_pixel(latitude, longitude, zoom):
    world = TILE_SIZE * (2 ** zoom)
    center_x = (longitude + 180.0) / 360.0 * world
    sine = math.sin(math.radians(latitude))
    center_y = (0.5 - math.log((1 + sine) / (1 - sine)) / (4 * math.pi)) * world
    return center_x, center_y


def tiles_covering(latitude, longitude, zoom, *, colour=(255, 255, 255)):
    """Complete tile set covering ``MAP_SIZE`` around a point (TMS rows)."""
    width, height = offline_location.MAP_SIZE
    center_x, center_y = world_pixel(latitude, longitude, zoom)
    left = math.floor(center_x - width / 2.0)
    top = math.floor(center_y - height / 2.0)
    first_x = math.floor(left / TILE_SIZE)
    last_x = math.floor((left + width - 1) / TILE_SIZE)
    first_y = math.floor(top / TILE_SIZE)
    last_y = math.floor((top + height - 1) / TILE_SIZE)
    tile_count = 2 ** zoom
    return {
        (zoom, column, tile_count - 1 - row): solid_png(colour)
        for column in range(first_x, last_x + 1)
        for row in range(first_y, last_y + 1)
    }


def create_synthetic_packs(directory):
    """Create a covered place pack and a complete z=10 map pack.

    Browser tests can reuse this to get a known location and its files.
    """
    root = Path(directory)
    place_db = root / "places.sqlite"
    build_place_database(
        place_db,
        [
            place_feature(
                "Sample City",
                polygon(120.0, 14.0, 121.0, 15.0),
                province="Sample Province",
            )
        ],
    )
    map_db = root / "map.mbtiles"
    build_mbtiles(
        map_db,
        tiles_covering(14.5, 120.5, 10),
        {"minzoom": "10", "maxzoom": "10", "bounds": "120,14,121,15"},
    )
    return {
        "place_db": place_db,
        "map_db": map_db,
        "latitude": 14.5,
        "longitude": 120.5,
        "accuracy": 45,
    }


class OfflineLocationTestCase(SimpleTestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)

    def settings_for(self, place_db=None, map_db=None):
        return override_settings(SIGN_IN_PLACE_DB=place_db, SIGN_IN_MAP_MBTILES=map_db)

    def detail(self, place_db=None, map_db=None, **point):
        latitude = point.get("latitude", 14.5)
        longitude = point.get("longitude", 120.5)
        accuracy = point.get("accuracy", 45)
        with self.settings_for(place_db, map_db):
            return offline_location.location_detail(latitude, longitude, accuracy)

    def place_pack(self, features, **kwargs):
        return build_place_database(self.root / "places.sqlite", features, **kwargs)

    def map_pack(self, tiles, metadata):
        return build_mbtiles(self.root / "map.mbtiles", tiles, metadata)


class PlaceLookupTests(OfflineLocationTestCase):
    def test_inside_boundary_returns_locality_province_and_country(self):
        place_db = self.place_pack(
            [place_feature("Sample City", polygon(120, 14, 121, 15), province="Sample Province")]
        )
        result = self.detail(place_db=place_db, latitude=14.5, longitude=120.5)
        self.assertEqual(result["place"], "Sample City, Sample Province, Philippines")
        self.assertIsNone(result["map_png"])
        self.assertIn("SIGN_IN_MAP_MBTILES", result["map_note"])

    def test_hole_is_not_guessed_as_locality(self):
        hole = square_ring(120.4, 14.4, 120.6, 14.6)
        city = polygon(120, 14, 121, 15, holes=[hole])
        place_db = self.place_pack(
            [place_feature("Sample City", city, province="Sample Province")]
        )
        inside_hole = self.detail(place_db=place_db, latitude=14.5, longitude=120.5)
        inside_land = self.detail(place_db=place_db, latitude=14.1, longitude=120.1)
        self.assertEqual(inside_hole["place"], "")
        self.assertIn("No place name", inside_hole["map_note"])
        self.assertEqual(inside_land["place"], "Sample City, Sample Province, Philippines")

    def test_multipolygon_island_is_matched(self):
        islands = multipolygon(
            polygon(120.0, 14.0, 120.4, 14.4),
            polygon(121.0, 15.0, 121.4, 15.4),
        )
        place_db = self.place_pack(
            [place_feature("Island Town", islands, region="Sample Region", country="Philippines")]
        )
        result = self.detail(place_db=place_db, latitude=15.2, longitude=121.2)
        self.assertEqual(result["place"], "Island Town, Sample Region, Philippines")

    def test_offshore_point_returns_no_place(self):
        place_db = self.place_pack([place_feature("Sample City", polygon(120, 14, 121, 15))])
        result = self.detail(place_db=place_db, latitude=10.0, longitude=125.0)
        self.assertEqual(result["place"], "")
        self.assertIn("No place name", result["map_note"])

    def test_overlapping_boundaries_are_ambiguous(self):
        place_db = self.place_pack(
            [
                place_feature("First City", polygon(120.0, 14.0, 121.0, 15.0)),
                place_feature("Second City", polygon(120.4, 14.4, 120.6, 14.6)),
            ]
        )
        result = self.detail(place_db=place_db, latitude=14.5, longitude=120.5)
        self.assertEqual(result["place"], "")
        self.assertIn("ambiguous", result["map_note"])

    def test_repeated_name_is_not_treated_as_ambiguous(self):
        place_db = self.place_pack(
            [
                place_feature("Sample City", polygon(120.0, 14.0, 121.0, 15.0)),
                place_feature("Sample City", polygon(120.2, 14.2, 120.8, 14.8)),
            ]
        )
        result = self.detail(place_db=place_db, latitude=14.5, longitude=120.5)
        self.assertEqual(result["place"], "Sample City, Philippines")

    def test_province_falls_back_to_region(self):
        place_db = self.place_pack(
            [place_feature("Sample City", polygon(120, 14, 121, 15), region="Sample Region")]
        )
        result = self.detail(place_db=place_db, latitude=14.5, longitude=120.5)
        self.assertEqual(result["place"], "Sample City, Sample Region, Philippines")

    def test_corrupt_geometry_does_not_hide_a_valid_match(self):
        invalid = place_feature("Broken City", {"type": "Polygon", "coordinates": "not-coordinates"})
        invalid["geometry"] = "not-json"
        valid = place_feature("Sample City", polygon(120.0, 14.0, 121.0, 15.0))
        place_db = self.place_pack([invalid, valid])
        result = self.detail(place_db=place_db, latitude=14.5, longitude=120.5)
        self.assertEqual(result["place"], "Sample City, Philippines")

    def test_missing_place_database_reports_specific_component(self):
        result = self.detail(
            place_db=self.root / "absent.sqlite",
            map_db=self.root / "absent.mbtiles",
        )
        self.assertEqual(result["place"], "")
        self.assertIn("SIGN_IN_PLACE_DB file was not found", result["map_note"])
        self.assertIn("SIGN_IN_MAP_MBTILES file was not found", result["map_note"])

    def test_unconfigured_place_database_is_reported(self):
        result = self.detail()
        self.assertIn("SIGN_IN_PLACE_DB is not configured", result["map_note"])

    def test_shared_boundary_is_not_assigned_to_one_city(self):
        place_db = self.place_pack([
            place_feature('West', polygon(120, 14, 121, 15)),
            place_feature('East', polygon(121, 14, 122, 15)),
        ])
        result = self.detail(place_db=place_db, latitude=14.5, longitude=121)
        self.assertEqual(result['place'], '')
        self.assertIn('ambiguous', result['map_note'])

    def test_unsupported_schema_version_is_refused(self):
        place_db = self.place_pack(
            [place_feature("Sample City", polygon(120, 14, 121, 15))],
            schema="sign-in-places/99",
        )
        result = self.detail(place_db=place_db, latitude=14.5, longitude=120.5)
        self.assertEqual(result["place"], "")
        self.assertIn("unsupported dataset version", result["map_note"])

    def test_repeated_lookup_does_not_modify_the_place_file(self):
        place_db = self.place_pack([place_feature("Sample City", polygon(120, 14, 121, 15))])
        before = hashlib.sha256(place_db.read_bytes()).hexdigest()
        listing = sorted(path.name for path in self.root.iterdir())
        for _ in range(3):
            self.detail(place_db=place_db, latitude=14.5, longitude=120.5)
        self.assertEqual(before, hashlib.sha256(place_db.read_bytes()).hexdigest())
        self.assertEqual(listing, sorted(path.name for path in self.root.iterdir()))


class MapCompositionTests(OfflineLocationTestCase):
    def test_tile_seams_and_tms_rows_are_aligned(self):
        metadata = {"minzoom": "2", "maxzoom": "2"}
        tiles = {
            (2, 1, 2): solid_png((255, 0, 0)),
            (2, 2, 2): solid_png((0, 128, 0)),
            (2, 1, 1): solid_png((0, 0, 255)),
            (2, 2, 1): solid_png((255, 255, 0)),
        }
        map_db = self.map_pack(tiles, metadata)
        result = self.detail(map_db=map_db, latitude=0.0, longitude=0.0, accuracy=1000)
        self.assertIsNotNone(result["map_png"])
        image = Image.open(BytesIO(result["map_png"])).convert("RGB")
        self.assertEqual(image.size, offline_location.MAP_SIZE)
        self.assertEqual(image.getpixel((10, 10)), (255, 0, 0))
        self.assertEqual(image.getpixel((470, 10)), (0, 128, 0))
        self.assertEqual(image.getpixel((10, 310)), (0, 0, 255))
        self.assertEqual(image.getpixel((470, 310)), (255, 255, 0))

    def test_missing_tile_returns_no_image_and_a_note(self):
        tiles = {(2, 1, 2): solid_png()}
        map_db = self.map_pack(tiles, {"minzoom": "2", "maxzoom": "2"})
        result = self.detail(map_db=map_db, latitude=0.0, longitude=0.0)
        self.assertIsNone(result["map_png"])
        self.assertIn("incomplete tile coverage", result["map_note"])

    def test_invalid_tile_returns_no_image(self):
        tiles = {
            key: b"not-a-png"
            for key in tiles_covering(0.0, 0.0, 2)
        }
        map_db = self.map_pack(tiles, {"minzoom": "2", "maxzoom": "2"})
        result = self.detail(map_db=map_db, latitude=0.0, longitude=0.0)
        self.assertIsNone(result["map_png"])
        self.assertIn("incomplete tile coverage", result["map_note"])

    def test_unsupported_tile_format_is_refused(self):
        map_db = self.map_pack(
            tiles_covering(0.0, 0.0, 2),
            {"format": "jpeg", "minzoom": "2", "maxzoom": "2"},
        )
        result = self.detail(map_db=map_db, latitude=0.0, longitude=0.0)
        self.assertIsNone(result["map_png"])
        self.assertIn("unsupported tile format", result["map_note"])

    def test_corrupt_map_database_is_graceful(self):
        map_db = self.root / "map.mbtiles"
        map_db.write_bytes(b"not a sqlite database")
        result = self.detail(map_db=map_db, latitude=0.0, longitude=0.0)
        self.assertIsNone(result["map_png"])
        self.assertIn("Map unavailable", result["map_note"])

    def test_radius_is_latitude_adjusted_at_multiple_zooms(self):
        self.assertTrue(math.isclose(
            offline_location.metres_per_pixel(0.0, 10),
            offline_location.EARTH_CIRCUMFERENCE_METRES / 262144,
            rel_tol=1e-12,
        ))
        for latitude in (0.0, 45.0, 60.0):
            for zoom in (8, 12, 16):
                expected = 1000.0 / offline_location.metres_per_pixel(latitude, zoom)
                actual = offline_location.accuracy_radius_pixels(latitude, 1000, zoom)
                self.assertTrue(math.isclose(actual, expected, rel_tol=1e-9))
        self.assertGreater(
            offline_location.accuracy_radius_pixels(60.0, 1000, 12),
            offline_location.accuracy_radius_pixels(0.0, 1000, 12),
        )

    def test_accuracy_circle_is_drawn_at_the_expected_radius(self):
        map_db = self.map_pack(
            tiles_covering(0.0, 0.0, 10),
            {"minzoom": "10", "maxzoom": "10"},
        )
        accuracy = 4000
        result = self.detail(map_db=map_db, latitude=0.0, longitude=0.0, accuracy=accuracy)
        self.assertIsNotNone(result["map_png"])
        image = Image.open(BytesIO(result["map_png"])).convert("RGB")
        center_x, center_y = world_pixel(0.0, 0.0, 10)
        left = math.floor(center_x - offline_location.MAP_SIZE[0] / 2)
        top = math.floor(center_y - offline_location.MAP_SIZE[1] / 2)
        radius = offline_location.accuracy_radius_pixels(0.0, accuracy, 10)
        pixel_y = round(center_y - top)
        expected_x = round(center_x - left - radius)
        samples = [
            image.getpixel((x, pixel_y))
            for x in range(expected_x - 3, expected_x + 4)
            if 0 <= x < image.width
        ]
        self.assertTrue(
            any(red > 150 and green < 140 and blue < 140 for red, green, blue in samples),
            f"no circle outline near x={expected_x}: {samples}",
        )

    def test_map_without_attribution_is_not_rendered(self):
        map_db = self.map_pack(tiles_covering(0, 0, 10), {'minzoom': '10', 'maxzoom': '10', 'attribution': ''})
        result = self.detail(map_db=map_db, latitude=0, longitude=0)
        self.assertIsNone(result['map_png'])
        self.assertIn('attribution', result['map_note'])

    def test_large_accuracy_is_reported_as_clipped(self):
        map_db = self.map_pack(
            {(0, 0, 0): solid_png()},
            {"minzoom": "0", "maxzoom": "0"},
        )
        result = self.detail(map_db=map_db, latitude=0.0, longitude=0.0, accuracy=50_000_000)
        self.assertIsNotNone(result["map_png"])
        self.assertIn("clipped", result["map_note"])

    def test_outside_web_mercator_is_rejected(self):
        map_db = self.map_pack({(0, 0, 0): solid_png()}, {"minzoom": "0", "maxzoom": "0"})
        result = self.detail(map_db=map_db, latitude=89.0, longitude=0.0)
        self.assertIsNone(result["map_png"])
        self.assertIn("outside Web Mercator coverage", result["map_note"])

    def test_outside_dataset_bounds_is_rejected(self):
        map_db = self.map_pack(
            tiles_covering(14.5, 120.5, 10),
            {"minzoom": "10", "maxzoom": "10", "bounds": "120,14,121,15"},
        )
        result = self.detail(map_db=map_db, latitude=0.0, longitude=0.0)
        self.assertIsNone(result["map_png"])
        self.assertIn("outside map coverage", result["map_note"])

    def test_repeated_composition_does_not_modify_the_map_file(self):
        map_db = self.map_pack(
            tiles_covering(0.0, 0.0, 10),
            {"minzoom": "10", "maxzoom": "10"},
        )
        before = hashlib.sha256(map_db.read_bytes()).hexdigest()
        listing = sorted(path.name for path in self.root.iterdir())
        for _ in range(3):
            self.detail(map_db=map_db, latitude=0.0, longitude=0.0, accuracy=500)
        self.assertEqual(before, hashlib.sha256(map_db.read_bytes()).hexdigest())
        self.assertEqual(listing, sorted(path.name for path in self.root.iterdir()))

    def test_attribution_includes_dataset_versions(self):
        place_db = self.place_pack([place_feature("Sample City", polygon(120, 14, 121, 15))])
        map_db = self.map_pack(
            tiles_covering(0.0, 0.0, 10),
            {"minzoom": "10", "maxzoom": "10"},
        )
        result = self.detail(place_db=place_db, map_db=map_db, latitude=0.0, longitude=0.0)
        self.assertIn(MAP_ATTRIBUTION, result["attribution"])
        self.assertIn(f"v{MAP_VERSION}", result["attribution"])
        self.assertIn(PLACE_ATTRIBUTION, result["attribution"])
        self.assertIn(f"v{PLACE_VERSION}", result["attribution"])

    def test_place_and_map_components_fall_back_independently(self):
        place_db = self.place_pack([place_feature("Sample City", polygon(120, 14, 121, 15))])
        result = self.detail(
            place_db=place_db,
            map_db=self.root / "absent.mbtiles",
            latitude=14.5,
            longitude=120.5,
        )
        self.assertEqual(result["place"], "Sample City, Philippines")
        self.assertIsNone(result["map_png"])
        self.assertIn("SIGN_IN_MAP_MBTILES file was not found", result["map_note"])

    def test_invalid_coordinates_return_the_contract_without_work(self):
        result = self.detail(latitude=91, longitude=0, accuracy=45)
        self.assertEqual(result["place"], "")
        self.assertIsNone(result["map_png"])
        self.assertIn("Coordinates are invalid", result["map_note"])


def _load_build_script():
    spec = importlib.util.spec_from_file_location("build_sign_in_places", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PackPreparationScriptTests(OfflineLocationTestCase):
    def setUp(self):
        super().setUp()
        self.script = _load_build_script()
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))

    def write_geojson(self, name="boundaries.geojson"):
        path = self.root / name
        payload = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {"name": "Sample City", "province": "Sample Province"},
                    "geometry": polygon(120.0, 14.0, 121.0, 15.0),
                }
            ],
        }
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_places_command_builds_a_pack_the_helper_can_use(self):
        output = self.root / "built.sqlite"
        code = self.script.main(
            [
                "places",
                "--input", str(self.write_geojson()),
                "--output", str(output),
                "--version", "2026.12",
                "--attribution", "Synthetic boundaries",
            ]
        )
        self.assertEqual(code, 0)
        errors, warnings, report = self.script.validate_place_database(output)
        self.assertEqual(errors, [])
        self.assertEqual(report["features"], 1)
        result = self.detail(place_db=output, latitude=14.5, longitude=120.5)
        self.assertEqual(result["place"], "Sample City, Sample Province, Philippines")
        self.assertIn("Synthetic boundaries", result["attribution"])
        self.assertIn("v2026.12", result["attribution"])

    def test_places_command_refuses_unsupported_geometry(self):
        source = self.root / "point.geojson"
        source.write_text(
            json.dumps(
                {
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "properties": {"name": "A Point"},
                            "geometry": {"type": "Point", "coordinates": [120, 14]},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        output = self.root / "rejected.sqlite"
        code = self.script.main(
            [
                "places",
                "--input", str(source),
                "--output", str(output),
                "--version", "2026.12",
                "--attribution", "Synthetic boundaries",
            ]
        )
        self.assertEqual(code, 2)
        self.assertFalse(output.exists())

    def test_build_does_not_delete_an_unrelated_temporary_file(self):
        source = self.write_geojson()
        other = self.root / '.built.sqlite.tmp'
        other.write_text('unrelated')
        self.script.build_places(source, self.root / 'built.sqlite', version='1', attribution='Fixture')
        self.assertEqual(other.read_text(), 'unrelated')

    def test_places_command_requires_force_to_replace(self):
        source = self.write_geojson()
        output = self.root / "built.sqlite"
        arguments = [
            "places",
            "--input", str(source),
            "--output", str(output),
            "--version", "2026.12",
            "--attribution", "Synthetic boundaries",
        ]
        self.assertEqual(self.script.main(arguments), 0)
        self.assertEqual(self.script.main(arguments), 2)
        self.assertEqual(self.script.main([*arguments, "--force"]), 0)

    def test_validate_command_accepts_good_packs_and_rejects_missing_attribution(self):
        place_db = self.place_pack([place_feature("Sample City", polygon(120, 14, 121, 15))])
        map_db = self.map_pack(
            tiles_covering(14.5, 120.5, 10),
            {"minzoom": "10", "maxzoom": "10", "bounds": "120,14,121,15"},
        )
        self.assertEqual(
            self.script.main(["validate", "--places", str(place_db), "--map", str(map_db)]),
            0,
        )
        unlicensed = self.root / "unlicensed.mbtiles"
        build_mbtiles(
            unlicensed,
            tiles_covering(14.5, 120.5, 10),
            {"minzoom": "10", "maxzoom": "10", "attribution": ""},
        )
        errors, _, _ = self.script.validate_map_database(unlicensed)
        self.assertTrue(any("attribution" in error for error in errors))
        self.assertEqual(
            self.script.main(["validate", "--map", str(unlicensed)]),
            1,
        )
