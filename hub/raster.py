"""Bounded raster decoding shared by uploads, offline maps and release tools."""

from dataclasses import dataclass
from io import BytesIO
import os
import shutil
import struct
import subprocess

import imagesize

SCREENSHOTS = ('PNG', 'JPEG', 'WEBP')


class TooLarge(ValueError):
    pass


def convert(data, *operations):
    executable = shutil.which('magick')
    if not executable and os.name != 'nt':
        executable = shutil.which('convert')
    if not executable:
        raise OSError('ImageMagick is required')
    try:
        result = subprocess.run([
            executable, '-regard-warnings', '-limit', 'thread', '1', '-limit', 'memory', '256MiB',
            '-limit', 'map', '256MiB', '-limit', 'disk', '0', '-limit', 'time', '15', *operations,
        ], input=data, capture_output=True, timeout=20)
    except subprocess.TimeoutExpired as exc:
        raise ValueError('Raster processing timed out') from exc
    if result.returncode or not result.stdout:
        raise ValueError('Raster processing failed')
    return result.stdout


@dataclass(frozen=True)
class Raster:
    format: str
    width: int
    height: int
    data: bytes

    @property
    def size(self):
        return self.width, self.height

    def render(self, *operations):
        # Never pass an upload name, URL or user-selected coder to ImageMagick.
        return convert(self.data, f'{self.format}:-[0]', '-colorspace', 'sRGB', '-strip', *operations)

    def pixels(self, mode='RGB'):
        pixels = self.render('-depth', '8', mode + ':-')
        if len(pixels) != self.width * self.height * len(mode):
            raise ValueError('Decoded dimensions differ from header')
        return pixels

    def verify(self):
        if self.render('-evaluate', 'Add', '0', '-format', '%wx%h', 'info:-') != f'{self.width}x{self.height}'.encode():
            raise ValueError('Invalid image dimensions')


def inspect_image(data, formats=SCREENSHOTS, max_pixels=16_000_000):
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        kind = 'PNG'
        offset = 8
        while offset + 12 <= len(data):
            chunk = data[offset + 4:offset + 8]
            if chunk == b'acTL':
                raise ValueError('Animated PNG')
            if chunk == b'IDAT':
                break
            offset += 12 + int.from_bytes(data[offset:offset + 4], 'big')
    elif data.startswith(b'\xff\xd8\xff'):
        kind = 'JPEG'
        if not data.endswith(b'\xff\xd9'):
            raise ValueError('Incomplete JPEG')
    elif data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        kind = 'WEBP'
        if data[12:16] == b'VP8X' and data[20:21] and data[20] & 2:
            raise ValueError('Animated WebP')
    elif data.startswith((b'GIF87a', b'GIF89a')):
        kind = 'GIF'
    else:
        raise ValueError('Unsupported image')
    if kind not in formats:
        raise ValueError('Unexpected format')
    try:
        width, height = imagesize.get(BytesIO(data), exif_rotation=False)
    except (IndexError, OverflowError, TypeError, struct.error) as exc:
        raise ValueError('Invalid image header') from exc
    if min(width, height) < 1:
        raise ValueError('Invalid image dimensions')
    if width * height > max_pixels:
        raise TooLarge('Image exceeds pixel limit')
    return Raster(kind, width, height, data)
