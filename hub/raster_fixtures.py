"""Small deterministic image fixtures shared by the application and script tests."""

from functools import lru_cache
from struct import unpack_from

from hub.raster import convert


@lru_cache(maxsize=32)
def png(width, height, color="black"):
    if isinstance(color, tuple):
        color = "#" + bytes(color).hex()
    return convert(None, "-size", f"{width}x{height}", f"xc:{color}", "-strip", "PNG24:-")


def rgb_at(pixels, width, x, y):
    return unpack_from("3B", pixels, 3 * (y * width + x))
