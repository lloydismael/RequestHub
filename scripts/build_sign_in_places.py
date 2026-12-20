#!/usr/bin/env python
"""Prepare and validate the offline sign-in place pack and map pack.

The application reads two licensed, versioned, read-only files that are
provisioned outside source control, static/media and container images:

* ``SIGN_IN_PLACE_DB`` - SQLite place index built by ``places`` below.
* ``SIGN_IN_MAP_MBTILES`` - raster MBTiles (Web Mercator, TMS rows, 256 px
  PNG tiles) validated by ``validate`` below.

Examples
--------
Build a place index from a licensed GeoJSON boundary file::

    .\\.venv\\Scripts\\python.exe scripts\\build_sign_in_places.py places ^
        --input D:\\packs\\ph-boundaries.geojson ^
        --output D:\\packs\\sign-in-places.sqlite ^
        --version 2026.12 ^
        --attribution "Boundaries: licensed provider, 2026" ^
        --country Philippines

Validate both packs before activating them::

    .\\.venv\\Scripts\\python.exe scripts\\build_sign_in_places.py validate ^
        --places D:\\packs\\sign-in-places.sqlite ^
        --map D:\\packs\\ph-map.mbtiles --json

Place dataset schema (schema ``sign-in-places/1``)::

    CREATE TABLE pack_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE places (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        province TEXT,
        region TEXT,
        country TEXT NOT NULL,
        min_lon REAL NOT NULL, min_lat REAL NOT NULL,
        max_lon REAL NOT NULL, max_lat REAL NOT NULL,
        geometry TEXT NOT NULL  -- GeoJSON Polygon/MultiPolygon, WGS84 lon/lat
    );
    CREATE INDEX places_bbox ON places (min_lon, max_lon, min_lat, max_lat);

``pack_meta`` keys written here: ``schema`` (``sign-in-places/1``),
``version``, ``attribution``, ``country``, ``source_sha256``,
``feature_count`` and ``bounds`` (``minlon,minlat,maxlon,maxlat``).

Map dataset: MBTiles 1.3 with ``metadata`` and ``tiles`` tables.  The
``metadata`` table must contain ``format=png``, ``minzoom`` and ``maxzoom``;
``attribution`` and ``version`` are required for display; ``bounds`` is
optional.  Tiles are 256-pixel PNG images addressed by XYZ column and TMS row.

No network access, no production data and no writes outside the requested
output path.  Existing output is replaced only with ``--force``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sqlite3
import struct
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hub.offline_location import SCHEMA_VERSION  # noqa: E402

TILE_SIZE = 256
MAX_TILE_BYTES = 1_500_000
MAX_ZOOM = 22
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

NAME_FIELDS = ("name", "NAME", "Name", "locality", "locality_name", "city", "municipality")
PROVINCE_FIELDS = ("province", "PROVINCE", "Province", "adm2", "province_name")
REGION_FIELDS = ("region", "REGION", "Region", "adm1", "region_name")
COUNTRY_FIELDS = ("country", "COUNTRY", "Country", "adm0", "country_name")


class PackBuildError(Exception):
    """Invalid input or an unsafe write request."""


def _field(properties, candidates, override=None):
    if not isinstance(properties, dict):
        return ""
    keys = (override,) if override else candidates
    for key in keys:
        value = properties.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
    return ""


def _normalise_ring(ring):
    if not isinstance(ring, (list, tuple)) or len(ring) < 3:
        raise PackBuildError("a polygon ring must have at least three positions")
    points = []
    for position in ring:
        if not isinstance(position, (list, tuple)) or len(position) < 2:
            raise PackBuildError("a polygon position must have longitude and latitude")
        longitude, latitude = position[0], position[1]
        if isinstance(longitude, bool) or isinstance(latitude, bool):
            raise PackBuildError("coordinates must be numbers")
        try:
            longitude = float(longitude)
            latitude = float(latitude)
        except (TypeError, ValueError) as exc:
            raise PackBuildError("coordinates must be numbers") from exc
        if not math.isfinite(longitude) or not math.isfinite(latitude):
            raise PackBuildError("coordinates must be finite")
        if not -180.0 <= longitude <= 180.0 or not -90.0 <= latitude <= 90.0:
            raise PackBuildError("coordinates must be WGS84 longitude/latitude")
        points.append([longitude, latitude])
    if points[0] != points[-1]:
        points.append(list(points[0]))
    if len(points) < 4:
        raise PackBuildError("a polygon ring must have at least three distinct positions")
    return points


def normalise_geometry(geometry, label="feature"):
    """Return a closed-ring GeoJSON Polygon/MultiPolygon or raise."""
    if not isinstance(geometry, dict):
        raise PackBuildError(f"{label}: geometry must be an object")
    geometry_type = geometry.get("type")
    coordinates = geometry.get("coordinates")
    if geometry_type == "Polygon":
        polygons = [coordinates]
    elif geometry_type == "MultiPolygon":
        polygons = coordinates
    else:
        raise PackBuildError(
            f"{label}: unsupported geometry type {geometry_type!r}; use Polygon or MultiPolygon"
        )
    if not isinstance(polygons, list) or not polygons:
        raise PackBuildError(f"{label}: geometry has no polygons")

    normalised = []
    for polygon_index, polygon in enumerate(polygons):
        if not isinstance(polygon, list) or not polygon:
            raise PackBuildError(f"{label}: polygon {polygon_index} has no rings")
        normalised.append([_normalise_ring(ring) for ring in polygon])
    if geometry_type == "Polygon":
        return {"type": "Polygon", "coordinates": normalised[0]}
    return {"type": "MultiPolygon", "coordinates": normalised}


def _geometry_bounds(geometry):
    min_lon = min_lat = math.inf
    max_lon = max_lat = -math.inf
    if geometry["type"] == "Polygon":
        polygons = [geometry["coordinates"]]
    else:
        polygons = geometry["coordinates"]
    for polygon in polygons:
        for ring in polygon:
            for longitude, latitude in ring:
                min_lon = min(min_lon, longitude)
                min_lat = min(min_lat, latitude)
                max_lon = max(max_lon, longitude)
                max_lat = max(max_lat, latitude)
    return min_lon, min_lat, max_lon, max_lat


def _iter_features(payload):
    if not isinstance(payload, dict):
        raise PackBuildError("GeoJSON root must be an object")
    root_type = payload.get("type")
    if root_type == "FeatureCollection":
        features = payload.get("features")
        if not isinstance(features, list) or not features:
            raise PackBuildError("FeatureCollection must contain features")
        for index, feature in enumerate(features):
            if not isinstance(feature, dict) or feature.get("type") != "Feature":
                raise PackBuildError(f"feature {index}: expected a GeoJSON Feature")
            yield index, feature
        return
    if root_type == "Feature":
        yield 0, payload
        return
    raise PackBuildError("GeoJSON root must be a FeatureCollection or Feature")


def _place_records(payload, *, country_default, fields):
    records = []
    for index, feature in _iter_features(payload):
        label = f"feature {index}"
        properties = feature.get("properties") or {}
        name = _field(properties, NAME_FIELDS, fields.get("name"))
        if not name:
            raise PackBuildError(f"{label}: no locality name was found")
        geometry = normalise_geometry(feature.get("geometry"), label)
        min_lon, min_lat, max_lon, max_lat = _geometry_bounds(geometry)
        records.append(
            {
                "name": name,
                "province": _field(properties, PROVINCE_FIELDS, fields.get("province")),
                "region": _field(properties, REGION_FIELDS, fields.get("region")),
                "country": _field(properties, COUNTRY_FIELDS, fields.get("country")) or country_default,
                "min_lon": min_lon,
                "min_lat": min_lat,
                "max_lon": max_lon,
                "max_lat": max_lat,
                "geometry": json.dumps(geometry, separators=(",", ":"), ensure_ascii=False),
            }
        )
    records.sort(key=lambda item: (item["name"], item["province"], item["region"], item["min_lon"], item["min_lat"]))
    return records


def build_places(
    input_path,
    output_path,
    *,
    version,
    attribution,
    country="Philippines",
    name_field=None,
    province_field=None,
    region_field=None,
    country_field=None,
    force=False,
    minimum_features=1,
):
    """Build a ``sign-in-places/1`` SQLite pack from a GeoJSON boundary file."""
    source = Path(input_path)
    destination = Path(output_path)
    if not version or not str(version).strip():
        raise PackBuildError("--version is required so the pack can be identified")
    if not attribution or not str(attribution).strip():
        raise PackBuildError("--attribution is required for the installed dataset")
    if not source.is_file():
        raise PackBuildError(f"input file was not found: {source}")
    if source.resolve() == destination.resolve():
        raise PackBuildError('input and output must be different files')
    if destination.exists() and not force:
        raise PackBuildError(f"output already exists; pass --force to replace it: {destination}")
    if not destination.parent.is_dir():
        raise PackBuildError(f"output directory does not exist: {destination.parent}")

    raw = source.read_bytes()
    try:
        payload = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackBuildError(f"input is not valid UTF-8 GeoJSON: {exc}") from exc

    fields = {
        "name": name_field,
        "province": province_field,
        "region": region_field,
        "country": country_field,
    }
    records = _place_records(payload, country_default=country, fields=fields)
    if len(records) < minimum_features:
        raise PackBuildError("input contains too few usable boundaries")

    min_lon = min(record["min_lon"] for record in records)
    min_lat = min(record["min_lat"] for record in records)
    max_lon = max(record["max_lon"] for record in records)
    max_lat = max(record["max_lat"] for record in records)
    meta = {
        "schema": SCHEMA_VERSION,
        "version": str(version).strip(),
        "attribution": str(attribution).strip(),
        "country": country,
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "feature_count": str(len(records)),
        "bounds": _format_bounds((min_lon, min_lat, max_lon, max_lat)),
    }

    with tempfile.NamedTemporaryFile(dir=destination.parent, suffix='.places.sqlite', delete=False) as handle:
        temporary = Path(handle.name)
    try:
        connection = sqlite3.connect(temporary)
        try:
            connection.executescript(
                """
                PRAGMA journal_mode = DELETE;
                PRAGMA synchronous = FULL;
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
            connection.executemany(
                "INSERT INTO pack_meta (key, value) VALUES (?, ?)",
                sorted(meta.items()),
            )
            connection.executemany(
                "INSERT INTO places (name, province, region, country, min_lon, min_lat, max_lon, max_lat, geometry) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        record["name"],
                        record["province"],
                        record["region"],
                        record["country"],
                        record["min_lon"],
                        record["min_lat"],
                        record["max_lon"],
                        record["max_lat"],
                        record["geometry"],
                    )
                    for record in records
                ],
            )
            connection.commit()
        finally:
            connection.close()
        errors, _, _ = validate_place_database(temporary)
        if errors:
            raise PackBuildError("built pack failed validation: " + "; ".join(errors))
        os.replace(temporary, destination)
    except Exception:
        if temporary.exists():
            temporary.unlink()
        raise

    return {
        "output": str(destination),
        "features": len(records),
        "version": meta["version"],
        "attribution": meta["attribution"],
        "bounds": meta["bounds"],
        "source_sha256": meta["source_sha256"],
    }


def _format_bounds(bounds):
    return ",".join(f"{value:.6f}" for value in bounds)


def _open_read_only(path):
    absolute = Path(path).resolve()
    return sqlite3.connect(f"{absolute.as_uri()}?mode=ro", uri=True, timeout=2.0)


def _table_columns(connection, table):
    try:
        return [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
    except sqlite3.Error:
        return []


def validate_place_database(path):
    """Return ``(errors, warnings, report)`` for a place pack, read-only."""
    errors = []
    warnings = []
    report = {"path": str(path)}
    if not Path(path).is_file():
        return [f"place pack not found: {path}"], warnings, report
    try:
        connection = _open_read_only(path)
    except sqlite3.Error as exc:
        return [f"place pack could not be opened: {exc}"], warnings, report
    try:
        integrity = connection.execute("PRAGMA quick_check").fetchone()
        if not integrity or integrity[0] != "ok":
            errors.append("place pack failed the SQLite integrity check")
        columns = _table_columns(connection, "places")
        required = {
            "id", "name", "province", "region", "country",
            "min_lon", "min_lat", "max_lon", "max_lat", "geometry",
        }
        missing = sorted(required - set(columns))
        if missing:
            errors.append("places table is missing columns: " + ", ".join(missing))
        if not _table_columns(connection, "pack_meta"):
            errors.append("pack_meta table is missing")
            meta = {}
        else:
            meta = dict(connection.execute("SELECT key, value FROM pack_meta").fetchall())
        report["meta"] = meta
        if meta.get("schema") != SCHEMA_VERSION:
            errors.append(f"pack_meta.schema must be {SCHEMA_VERSION!r}")
        for key in ("version", "attribution", "country", "source_sha256", "feature_count", "bounds"):
            if not meta.get(key):
                if key in ("version", "attribution"):
                    errors.append(f"pack_meta.{key} is required")
                else:
                    warnings.append(f"pack_meta.{key} is missing")
        if not missing:
            count = connection.execute("SELECT COUNT(*) FROM places").fetchone()[0]
            report["features"] = count
            if count == 0:
                errors.append("places table is empty")
            invalid = connection.execute(
                "SELECT COUNT(*) FROM places WHERE min_lon > max_lon OR min_lat > max_lat "
                "OR min_lon < -180 OR max_lon > 180 OR min_lat < -90 OR max_lat > 90"
            ).fetchone()[0]
            if invalid:
                errors.append(f"{invalid} place row(s) have invalid bounds")
            bad_geometry = 0
            for (geometry,) in connection.execute("SELECT geometry FROM places LIMIT 2000"):
                try:
                    parsed = json.loads(geometry)
                except (TypeError, ValueError):
                    bad_geometry += 1
                    continue
                if not isinstance(parsed, dict) or parsed.get("type") not in ("Polygon", "MultiPolygon"):
                    bad_geometry += 1
            if bad_geometry:
                errors.append(f"{bad_geometry} place row(s) have unusable geometry")
            if meta.get("feature_count") and str(count) != str(meta.get("feature_count")):
                warnings.append("feature_count does not match the number of rows")
    except sqlite3.Error as exc:
        errors.append(f"place pack could not be read: {exc}")
    finally:
        connection.close()
    return errors, warnings, report


def validate_map_database(path, sample_tiles=50):
    """Return ``(errors, warnings, report)`` for an MBTiles pack, read-only."""
    errors = []
    warnings = []
    report = {"path": str(path)}
    if not Path(path).is_file():
        return [f"map pack not found: {path}"], warnings, report
    try:
        connection = _open_read_only(path)
    except sqlite3.Error as exc:
        return [f"map pack could not be opened: {exc}"], warnings, report
    try:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        for table in ("metadata", "tiles"):
            if table not in tables:
                errors.append(f"MBTiles table is missing: {table}")
        if "metadata" in tables:
            meta = dict(connection.execute("SELECT name, value FROM metadata").fetchall())
            report["meta"] = meta
            if (meta.get("format") or "").lower() != "png":
                errors.append("metadata.format must be 'png'")
            if not (meta.get("attribution") or "").strip():
                errors.append("metadata.attribution is required")
            if not (meta.get("version") or "").strip():
                errors.append("metadata.version is required")
            try:
                min_zoom = int(meta.get("minzoom", ""))
                max_zoom = int(meta.get("maxzoom", ""))
            except (TypeError, ValueError):
                errors.append("metadata.minzoom and metadata.maxzoom must be integers")
                min_zoom = max_zoom = None
            if min_zoom is not None:
                if not 0 <= min_zoom <= max_zoom <= MAX_ZOOM:
                    errors.append("metadata zoom range must satisfy 0 <= minzoom <= maxzoom <= 22")
                report["zooms"] = [min_zoom, max_zoom]
            bounds = _parse_bounds(meta.get("bounds"))
            if meta.get("bounds") and bounds is None:
                errors.append("metadata.bounds must be minlon,minlat,maxlon,maxlat")
            report["bounds"] = bounds
        if "tiles" in tables:
            columns = set(_table_columns(connection, "tiles"))
            if not {"zoom_level", "tile_column", "tile_row", "tile_data"} <= columns:
                errors.append("tiles table is missing zoom_level/tile_column/tile_row/tile_data")
            else:
                count = connection.execute("SELECT COUNT(*) FROM tiles").fetchone()[0]
                report["tiles"] = count
                if count == 0:
                    errors.append("tiles table is empty")
                checked = 0
                for zoom, column, row, length, data in connection.execute(
                    "SELECT zoom_level, tile_column, tile_row, length(tile_data), tile_data "
                    "FROM tiles LIMIT ?",
                    (max(1, int(sample_tiles)),),
                ):
                    checked += 1
                    if not 0 <= zoom <= MAX_ZOOM:
                        errors.append(f"tile {zoom}/{column}/{row} has an invalid zoom")
                    elif column < 0 or row < 0 or column >= 2 ** zoom or row >= 2 ** zoom:
                        errors.append(f"tile {zoom}/{column}/{row} lies outside the tile matrix")
                    if length is None or length > MAX_TILE_BYTES:
                        errors.append(f"tile {zoom}/{column}/{row} is too large")
                    elif not _valid_png_tile(data):
                        errors.append(f"tile {zoom}/{column}/{row} is not a 256x256 PNG")
                report["tiles_checked"] = checked
    except sqlite3.Error as exc:
        errors.append(f"map pack could not be read: {exc}")
    finally:
        connection.close()
    return errors, warnings, report


def _valid_png_tile(data):
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return False
    raw = bytes(data)
    if len(raw) < 33 or not raw.startswith(PNG_SIGNATURE):
        return False
    try:
        width, height = struct.unpack(">II", raw[16:24])
    except struct.error:
        return False
    return width == TILE_SIZE and height == TILE_SIZE


def _parse_bounds(value):
    if not value:
        return None
    try:
        parts = [float(part) for part in str(value).split(",")]
    except (TypeError, ValueError):
        return None
    if len(parts) != 4 or not all(math.isfinite(part) for part in parts):
        return None
    min_lon, min_lat, max_lon, max_lat = parts
    if min_lon >= max_lon or min_lat >= max_lat:
        return None
    return min_lon, min_lat, max_lon, max_lat


def _print_report(report):
    for key in ("output", "features", "version", "bounds", "source_sha256", "tiles", "tiles_checked"):
        if key in report and report[key] not in (None, ""):
            print(f"{key}: {report[key]}")


def _build_parser():
    epilog = __doc__
    parser = argparse.ArgumentParser(
        prog="build_sign_in_places.py",
        description="Prepare and validate the offline sign-in place and map packs.",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    places = subparsers.add_parser(
        "places",
        help="Build a sign-in-places/1 SQLite pack from a GeoJSON boundary file.",
        description=(
            "Build the place index. Input must be a GeoJSON FeatureCollection (or Feature) "
            "of Polygon/MultiPolygon boundaries in WGS84 longitude/latitude."
        ),
    )
    places.add_argument("--input", required=True, help="Licensed boundary GeoJSON file.")
    places.add_argument("--output", required=True, help="Destination SQLite file (absolute path recommended).")
    places.add_argument("--version", required=True, help="Dataset version stored in pack_meta.version.")
    places.add_argument(
        "--attribution", required=True,
        help="Required licence attribution shown beside the map.",
    )
    places.add_argument("--country", default="Philippines", help="Country used when a feature has none.")
    places.add_argument("--name-field", help="Single property name for the locality (default: common names).")
    places.add_argument("--province-field", help="Single property name for the province.")
    places.add_argument("--region-field", help="Single property name for the region.")
    places.add_argument("--country-field", help="Single property name for the country.")
    places.add_argument("--force", action="store_true", help="Replace an existing output file.")

    validate = subparsers.add_parser(
        "validate",
        help="Validate the place pack and/or map pack without modifying them.",
        description="Run read-only schema, integrity and sample-tile checks.",
    )
    validate.add_argument("--places", help="sign-in-places SQLite pack to validate.")
    validate.add_argument("--map", help="MBTiles map pack to validate.")
    validate.add_argument("--sample-tiles", type=int, default=50, help="Tiles sampled per map pack.")
    validate.add_argument("--json", action="store_true", help="Emit the report as JSON.")
    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "places":
        try:
            report = build_places(
                args.input,
                args.output,
                version=args.version,
                attribution=args.attribution,
                country=args.country,
                name_field=args.name_field,
                province_field=args.province_field,
                region_field=args.region_field,
                country_field=args.country_field,
                force=args.force,
            )
        except PackBuildError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        _print_report(report)
        print("places pack built")
        return 0

    if not args.places and not args.map:
        print("error: pass --places and/or --map to validate", file=sys.stderr)
        return 2

    errors = []
    warnings = []
    reports = []
    if args.places:
        place_errors, place_warnings, place_report = validate_place_database(args.places)
        errors.extend(place_errors)
        warnings.extend(place_warnings)
        reports.append({"places": place_report})
    if args.map:
        map_errors, map_warnings, map_report = validate_map_database(args.map, args.sample_tiles)
        errors.extend(map_errors)
        warnings.extend(map_warnings)
        reports.append({"map": map_report})

    if args.json:
        print(json.dumps({"errors": errors, "warnings": warnings, "reports": reports}, indent=2))
    else:
        for message in errors:
            print(f"error: {message}")
        for message in warnings:
            print(f"warning: {message}")
        for entry in reports:
            for name, report in entry.items():
                print(f"{name}: {report.get('path')}")
                _print_report(report)
    if errors:
        return 1
    print("packs are valid")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
