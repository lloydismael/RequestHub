"""Offline place naming and static map composition for sign-in locations.

Public contract
---------------
``location_detail(latitude, longitude, accuracy)`` reads
``settings.SIGN_IN_PLACE_DB`` and ``settings.SIGN_IN_MAP_MBTILES`` (absolute
paths to locally provisioned, read-only files) and returns::

    {
        "place": "Sample City, Sample Province, Philippines",  # or ""
        "map_png": b"\\x89PNG...",                              # or None
        "map_note": "Accuracy circle is clipped by the map edge.",  # or ""
        "attribution": "Synthetic map data (v2026.12) | ...",
    }

``map_note`` also carries the specific place problem (for example a missing
``SIGN_IN_PLACE_DB``) so the caller can render one honest status line.  The
function never raises for missing, corrupt or out-of-coverage data, never
writes to either file, and never contacts the network.

Place dataset schema (SQLite, ``schema = "sign-in-places/1"``)::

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

Required ``pack_meta`` keys: ``schema`` (must be ``sign-in-places/1``),
``version`` and ``attribution``.  ``source_sha256`` and ``bounds`` are
informational.  Prepare packs with ``scripts/build_sign_in_places.py``.

Map dataset: MBTiles 1.3, Web Mercator XYZ columns with TMS rows, 256-pixel
PNG tiles, plus ``metadata`` keys ``format=png``, ``minzoom``, ``maxzoom``,
optional ``bounds``, and ``attribution``/``version`` for display.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from django.conf import settings

from .raster import convert, inspect_image

SCHEMA_VERSION = "sign-in-places/1"

MAP_SIZE = (480, 320)
TILE_SIZE = 256
EARTH_CIRCUMFERENCE_METRES = 40075016.686
MAX_MAP_ZOOM = 22
DEFAULT_MAP_ZOOM = 14
MAX_ZOOM_ATTEMPTS = 6
MAX_TILES = 48
MAX_TILE_BYTES = 1_500_000
MAX_PLACE_CANDIDATES = 25
MAX_PLACE_CHECKS = 12
MAX_GEOMETRY_POINTS = 100_000
SQLITE_TIMEOUT_SECONDS = 2.0
TARGET_RADIUS_FRACTION = 0.22
FIT_RADIUS_FRACTION = 0.45

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PIN_COLOUR = (179, 38, 30, 255)
PIN_RING = (255, 255, 255, 255)
CIRCLE_FILL = (179, 38, 30, 48)
CIRCLE_OUTLINE = (179, 38, 30, 255)
MAP_BACKGROUND = (233, 238, 242, 255)
LABEL_FILL = (255, 255, 255, 235)
LABEL_TEXT = (32, 37, 42, 255)

PLACE_SETTING = "SIGN_IN_PLACE_DB"
MAP_SETTING = "SIGN_IN_MAP_MBTILES"

NOTE_INVALID_COORDS = "Coordinates are invalid."
NOTE_NO_PLACE = "No place name was matched in the installed dataset."
NOTE_AMBIGUOUS = "Place lookup is ambiguous; no locality was chosen."
NOTE_OUT_OF_SCALE = "Accuracy circle is out of scale at the lowest available zoom."
NOTE_CIRCLE_CLIPPED = "Accuracy circle is clipped by the map edge."
NOTE_WORLD_CLIPPED = "Map is clipped at the edge of the world."
NOTE_INCOMPLETE_TILES = "Map unavailable: incomplete tile coverage."


class _PackError(Exception):
    """A local dataset problem that must degrade to a note, never a crash."""


class _TileUnavailable(_PackError):
    """The selected zoom lacks complete tiles; a lower zoom may still work."""


class _GeometryError(ValueError):
    """A stored boundary is malformed and must be ignored."""


def location_detail(latitude, longitude, accuracy):
    """Return the offline place name and a composed PNG map for a point.

    ``accuracy`` is a radius in metres.  It may be ``None`` when the reading
    has no uncertainty, in which case the map is still composed without a
    radius circle.  The result always has the four documented keys.
    """
    place_notes = []
    map_notes = []
    place = ""
    map_png = None

    point = _validate_point(latitude, longitude)
    place_path, place_problem = _dataset_path(PLACE_SETTING, "Place lookup")
    map_path, map_problem = _dataset_path(MAP_SETTING, "Map")

    place_meta, place_meta_problem = _read_metadata(place_path, "pack_meta", "key", "Place lookup")
    map_meta, map_meta_problem = _read_metadata(map_path, "metadata", "name", "Map")
    attribution = _compose_attribution(place_meta, map_meta)

    if point is None:
        return {
            "place": "",
            "map_png": None,
            "map_note": NOTE_INVALID_COORDS,
            "attribution": attribution,
        }

    latitude, longitude = point

    if place_problem:
        place_notes.append(place_problem)
    elif place_meta_problem:
        place_notes.append(place_meta_problem)
    elif _unsupported_place_schema(place_meta):
        place_notes.append("Place lookup unavailable: unsupported dataset version.")
    else:
        place, place_note = _lookup_place(place_path, latitude, longitude)
        if place_note:
            place_notes.append(place_note)

    if map_problem:
        map_notes.append(map_problem)
    elif map_meta_problem:
        map_notes.append(map_meta_problem)
    else:
        map_png, map_note = _render_map(map_path, map_meta, latitude, longitude, accuracy)
        if map_note:
            map_notes.append(map_note)

    notes = [note for note in (*place_notes, *map_notes) if note]
    return {
        "place": place,
        "map_png": map_png,
        "map_note": " ".join(notes),
        "attribution": attribution,
    }


def metres_per_pixel(latitude, zoom):
    """Ground metres represented by one map pixel at ``latitude`` and ``zoom``."""
    if not 0 <= zoom <= MAX_MAP_ZOOM:
        raise ValueError("zoom is outside the supported range")
    cosine = math.cos(math.radians(latitude))
    if cosine <= 0:
        raise ValueError("latitude is outside the Web Mercator range")
    return EARTH_CIRCUMFERENCE_METRES * cosine / (TILE_SIZE * (2 ** zoom))


def accuracy_radius_pixels(latitude, accuracy, zoom):
    """Radius of an accuracy circle in pixels, before any clipping."""
    radius = _coerce_accuracy(accuracy)
    if radius is None or radius <= 0:
        return 0.0
    return radius / metres_per_pixel(latitude, zoom)


def _validate_point(latitude, longitude):
    try:
        lat = float(latitude)
        lon = float(longitude)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(lat) or not math.isfinite(lon):
        return None
    if not -90.0 <= lat <= 90.0 or not -180.0 <= lon <= 180.0:
        return None
    return lat, lon


def _coerce_accuracy(accuracy):
    if accuracy is None:
        return None
    try:
        value = float(accuracy)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def _dataset_path(setting_name, label):
    raw = getattr(settings, setting_name, None)
    if raw is None or str(raw).strip() == "":
        return None, f"{label} unavailable: {setting_name} is not configured."
    try:
        path = Path(os.fspath(raw))
    except (TypeError, ValueError):
        return None, f"{label} unavailable: {setting_name} must be a file path."
    if not path.is_absolute():
        return None, f"{label} unavailable: {setting_name} must be an absolute path."
    if not path.is_file():
        return None, f"{label} unavailable: {setting_name} file was not found."
    return path, None


def _connect_read_only(path):
    uri = f"{path.as_uri()}?mode=ro"
    try:
        connection = sqlite3.connect(
            uri,
            uri=True,
            timeout=SQLITE_TIMEOUT_SECONDS,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
    except sqlite3.Error as exc:
        raise _PackError("dataset could not be opened") from exc
    return connection


def _read_metadata(path, table, key_column, label):
    if path is None:
        return {}, None
    try:
        with closing(_connect_read_only(path)) as connection:
            rows = connection.execute(f"SELECT {key_column}, value FROM {table}").fetchall()
    except _PackError as exc:
        return {}, f"{label} unavailable: {exc}."
    except (OSError, sqlite3.Error, ValueError):
        return {}, f"{label} unavailable: dataset could not be read."
    meta = {}
    for row in rows:
        key = row[0]
        value = row[1]
        if isinstance(key, str) and value is not None:
            meta[key.strip().lower()] = str(value).strip()
    if not meta.get('attribution') or not meta.get('version'):
        return {}, f'{label} unavailable: dataset attribution or version is missing.'
    return meta, None


def _unsupported_place_schema(meta):
    return meta.get('schema') != SCHEMA_VERSION


def _compose_attribution(place_meta, map_meta):
    parts = []
    for meta, fallback in ((map_meta, "Map dataset"), (place_meta, "Place dataset")):
        attribution = (meta.get("attribution") or "").strip()
        version = (meta.get("version") or meta.get("pack_version") or "").strip()
        if not attribution and not version:
            continue
        label = attribution or fallback
        if version:
            label = f"{label} (v{version})"
        parts.append(label)
    return " | ".join(parts)


def _lookup_place(path, latitude, longitude):
    try:
        with closing(_connect_read_only(path)) as connection:
            rows = connection.execute(
                "SELECT name, province, region, country, geometry FROM places "
                "WHERE min_lon <= ? AND max_lon >= ? AND min_lat <= ? AND max_lat >= ? "
                "ORDER BY ((max_lon - min_lon) * (max_lat - min_lat)) ASC, id ASC "
                "LIMIT ?",
                (longitude, longitude, latitude, latitude, MAX_PLACE_CANDIDATES + 1),
            ).fetchall()
    except (_PackError, sqlite3.Error, OSError, ValueError):
        return "", "Place lookup unavailable: dataset could not be read."

    overflow = len(rows) > MAX_PLACE_CANDIDATES
    rows = rows[:MAX_PLACE_CANDIDATES]
    matches = []
    budget_exhausted = False

    for index, row in enumerate(rows):
        if index >= MAX_PLACE_CHECKS:
            budget_exhausted = True
            break
        try:
            geometry = _parse_geometry(row["geometry"])
        except (RecursionError, OverflowError, TypeError, ValueError):
            continue
        if geometry is None:
            continue
        if _geometry_contains(geometry, longitude, latitude):
            matches.append(row)

    names = []
    for row in matches:
        display = _display_name(row["name"], row["province"], row["region"], row["country"])
        if display and display not in names:
            names.append(display)

    if overflow or budget_exhausted or len(names) > 1:
        return "", NOTE_AMBIGUOUS
    if names:
        return names[0], ""
    return "", NOTE_NO_PLACE


def _display_name(name, province, region, country):
    parts = []
    for value in (name, province if _clean(province) else region, country):
        text = _clean(value)
        if text and text.casefold() not in {part.casefold() for part in parts}:
            parts.append(text)
    return ", ".join(parts)


def _clean(value):
    return value.strip() if isinstance(value, str) else ""


def _parse_geometry(raw):
    if not isinstance(raw, str) or len(raw) > 4_000_000:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    geometry_type = payload.get("type")
    coordinates = payload.get("coordinates")
    if geometry_type == "Polygon":
        polygons = [coordinates]
    elif geometry_type == "MultiPolygon":
        polygons = coordinates
    else:
        return None
    if not isinstance(polygons, list) or not polygons:
        return None

    parsed = []
    total_points = 0
    for polygon in polygons:
        if not isinstance(polygon, list) or not polygon:
            raise _GeometryError("polygon has no rings")
        rings = []
        for ring in polygon:
            parsed_ring = _parse_ring(ring)
            total_points += len(parsed_ring)
            if total_points > MAX_GEOMETRY_POINTS:
                raise _GeometryError("geometry is too large")
            rings.append(parsed_ring)
        parsed.append(tuple(rings))
    return tuple(parsed)


def _parse_ring(ring):
    if not isinstance(ring, (list, tuple)) or len(ring) < 3:
        raise _GeometryError("ring is too short")
    points = []
    for point in ring:
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            raise _GeometryError("ring point is malformed")
        lon, lat = point[0], point[1]
        if isinstance(lon, bool) or isinstance(lat, bool):
            raise _GeometryError("ring point is not numeric")
        try:
            lon = float(lon)
            lat = float(lat)
        except (TypeError, ValueError) as exc:
            raise _GeometryError("ring point is not numeric") from exc
        if not math.isfinite(lon) or not math.isfinite(lat):
            raise _GeometryError("ring point is not finite")
        if not -180.0 <= lon <= 180.0 or not -90.0 <= lat <= 90.0:
            raise _GeometryError("ring point is outside WGS84")
        points.append((lon, lat))
    if points[0] != points[-1]:
        points.append(points[0])
    if len(points) < 4:
        raise _GeometryError("ring has too few points")
    return tuple(points)


def _geometry_contains(polygons, longitude, latitude):
    for rings in polygons:
        outer = rings[0]
        if not _ring_contains(outer, longitude, latitude):
            continue
        if any(_ring_contains(hole, longitude, latitude) for hole in rings[1:]):
            continue
        return True
    return False


def _ring_contains(ring, x, y):
    inside = False
    previous_x, previous_y = ring[0]
    for current_x, current_y in ring[1:]:
        if (min(previous_y, current_y) <= y <= max(previous_y, current_y)
                and min(previous_x, current_x) <= x <= max(previous_x, current_x)):
            cross = (x - previous_x) * (current_y - previous_y) - (y - previous_y) * (current_x - previous_x)
            if math.isclose(cross, 0, abs_tol=1e-14):
                # Count both neighbours on a shared edge so lookup reports ambiguity.
                return True
        if (current_y > y) != (previous_y > y):
            crossing_x = (previous_x - current_x) * (y - current_y) / (previous_y - current_y) + current_x
            if x < crossing_x:
                inside = not inside
        previous_x, previous_y = current_x, current_y
    return inside


def _render_map(path, meta, latitude, longitude, accuracy):
    tile_format = meta.get('format', '').lower()
    if tile_format != 'png':
        return None, f"Map unavailable: unsupported tile format {tile_format!r}."
    if abs(latitude) > 85.05112878:
        return None, "Map unavailable: location is outside Web Mercator coverage."

    try:
        min_zoom = int(meta['minzoom'])
        max_zoom = int(meta['maxzoom'])
        if not 0 <= min_zoom <= max_zoom <= MAX_MAP_ZOOM:
            raise ValueError
    except (KeyError, ValueError):
        return None, "Map unavailable: zoom metadata is invalid."

    bounds = _parse_bounds(meta.get("bounds"))
    if meta.get('bounds') and bounds is None:
        return None, 'Map unavailable: invalid coverage bounds.'
    if bounds is not None and not _bounds_contains(bounds, longitude, latitude):
        return None, "Map unavailable: location is outside map coverage."

    radius = _coerce_accuracy(accuracy)
    start_zoom = _target_zoom(latitude, radius, min_zoom, max_zoom)
    last_note = NOTE_INCOMPLETE_TILES

    for offset in range(MAX_ZOOM_ATTEMPTS):
        zoom = start_zoom - offset
        if zoom < min_zoom:
            break
        try:
            with closing(_connect_read_only(path)) as connection:
                return _compose_map(connection, latitude, longitude, radius, zoom, min_zoom)
        except _TileUnavailable:
            last_note = NOTE_INCOMPLETE_TILES
            continue
        except _PackError as exc:
            return None, f"Map unavailable: {exc}."
        except (OSError, sqlite3.Error, ValueError):
            return None, "Map unavailable: dataset could not be read."

    return None, last_note


def _target_zoom(latitude, accuracy, min_zoom, max_zoom):
    if accuracy is None or accuracy <= 0:
        return max(min_zoom, min(max_zoom, DEFAULT_MAP_ZOOM))
    cosine = math.cos(math.radians(latitude))
    if cosine <= 0:
        return min_zoom
    target_pixels = min(MAP_SIZE) * TARGET_RADIUS_FRACTION
    ideal = math.log2(
        target_pixels * EARTH_CIRCUMFERENCE_METRES * cosine / (TILE_SIZE * accuracy)
    )
    if not math.isfinite(ideal):
        return min_zoom
    return max(min_zoom, min(max_zoom, int(round(ideal))))


def _compose_map(connection, latitude, longitude, accuracy, zoom, min_zoom):
    width, height = MAP_SIZE
    world = TILE_SIZE * (2 ** zoom)
    center_x = (longitude + 180.0) / 360.0 * world
    sine = math.sin(math.radians(latitude))
    center_y = (0.5 - math.log((1 + sine) / (1 - sine)) / (4 * math.pi)) * world

    left = math.floor(center_x - width / 2.0)
    top = math.floor(center_y - height / 2.0)
    first_x = math.floor(left / TILE_SIZE)
    last_x = math.floor((left + width - 1) / TILE_SIZE)
    first_y = math.floor(top / TILE_SIZE)
    last_y = math.floor((top + height - 1) / TILE_SIZE)
    tile_columns = last_x - first_x + 1
    tile_rows = last_y - first_y + 1
    if tile_columns * tile_rows > MAX_TILES:
        raise _PackError("map area requires too many tiles")

    tile_count = 2 ** zoom
    canvas = bytearray(bytes(MAP_BACKGROUND) * (width * height))
    world_clipped = False
    missing = False
    invalid = False

    for tile_x in range(first_x, last_x + 1):
        for tile_y in range(first_y, last_y + 1):
            if not (0 <= tile_x < tile_count and 0 <= tile_y < tile_count):
                world_clipped = True
                continue
            tms_row = tile_count - 1 - tile_y
            tile = _read_tile(connection, zoom, tile_x, tms_row)
            if tile is None:
                missing = True
                continue
            if tile is False:
                invalid = True
                continue
            x, y = tile_x * TILE_SIZE - left, tile_y * TILE_SIZE - top
            start, end = max(0, -x), min(TILE_SIZE, width - x)
            for row in range(max(0, -y), min(TILE_SIZE, height - y)):
                src = (row * TILE_SIZE + start) * 4
                dst = ((row + y) * width + x + start) * 4
                count = (end - start) * 4
                canvas[dst:dst + count] = tile[src:src + count]

    if missing or invalid:
        raise _TileUnavailable("tiles are incomplete")

    radius_pixels = 0.0
    if accuracy is not None and accuracy > 0:
        radius_pixels = accuracy / metres_per_pixel(latitude, zoom)

    drawing = ['-size', f'{width}x{height}', '-depth', '8', 'RGBA:-',
               '-background', _colour(MAP_BACKGROUND), '-alpha', 'remove', '-alpha', 'off']
    center = (center_x - left, center_y - top)
    circle_clipped = False

    if radius_pixels > 0:
        circle_clipped = (
            center[0] - radius_pixels < 0
            or center[0] + radius_pixels > width
            or center[1] - radius_pixels < 0
            or center[1] + radius_pixels > height
        )
        if radius_pixels > math.hypot(width, height) / 2 + 2:
            drawing.extend(['-fill', _colour(CIRCLE_FILL), '-draw', f'rectangle 0,0 {width},{height}'])
        else:
            _circle(drawing, center, radius_pixels, CIRCLE_FILL, CIRCLE_OUTLINE)
        _draw_accuracy_label(drawing, center, radius_pixels, accuracy)

    _circle(drawing, center, 6, PIN_COLOUR, PIN_RING)

    notes = []
    if radius_pixels > 0 and radius_pixels > min(MAP_SIZE) * FIT_RADIUS_FRACTION and zoom == min_zoom:
        notes.append(NOTE_OUT_OF_SCALE)
    if circle_clipped:
        notes.append(NOTE_CIRCLE_CLIPPED)
    if world_clipped:
        notes.append(NOTE_WORLD_CLIPPED)

    return convert(bytes(canvas), *drawing, '-strip', 'PNG:-'), " ".join(notes)


def _colour(rgba):
    return '#' + bytes(rgba).hex()


def _circle(drawing, center, radius, fill, outline):
    x, y = center
    drawing.extend(['-fill', _colour(fill), '-stroke', _colour(outline), '-strokewidth', '2',
                    '-draw', f'circle {x},{y} {x + radius},{y}', '-stroke', 'none'])


def _read_tile(connection, zoom, column, row):
    try:
        record = connection.execute(
            "SELECT tile_data FROM tiles "
            "WHERE zoom_level = ? AND tile_column = ? AND tile_row = ? "
            "LIMIT 1",
            (zoom, column, row),
        ).fetchone()
    except sqlite3.Error as exc:
        raise _PackError("tile table could not be read") from exc
    if record is None:
        return None
    data = record[0]
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return False
    raw = bytes(data)
    if not raw or len(raw) > MAX_TILE_BYTES or not raw.startswith(PNG_SIGNATURE):
        return False
    try:
        image = inspect_image(raw, ('PNG',), TILE_SIZE ** 2)
        return image.pixels('RGBA') if image.size == (TILE_SIZE, TILE_SIZE) else False
    except (OSError, ValueError):
        return False


def _draw_accuracy_label(drawing, center, radius_pixels, accuracy):
    text = f"{_format_distance(accuracy)} radius"
    half_width = min(len(text) * 5, MAP_SIZE[0] // 2 - 4)
    x = round(min(max(half_width + 4, center[0]), MAP_SIZE[0] - half_width - 4))
    y = round(min(max(16, center[1] - radius_pixels - 16), MAP_SIZE[1] - 16))
    drawing.extend([
        '-fill', _colour(LABEL_FILL), '-draw', f'rectangle {x-half_width},{y-12} {x+half_width},{y+12}',
        '-font', 'Arial' if os.name == 'nt' else 'DejaVu-Sans', '-pointsize', '14',
        '-fill', _colour(LABEL_TEXT), '-gravity', 'center', '-annotate',
        f'{x - MAP_SIZE[0] // 2:+d}{y - MAP_SIZE[1] // 2:+d}', text,
    ])


def _format_distance(metres):
    if metres >= 1000:
        return f"{metres / 1000:.1f} km"
    if metres >= 10:
        return f"{metres:.0f} m"
    return f"{metres:.1f} m"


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


def _bounds_contains(bounds, longitude, latitude):
    min_lon, min_lat, max_lon, max_lat = bounds
    return min_lon <= longitude <= max_lon and min_lat <= latitude <= max_lat
