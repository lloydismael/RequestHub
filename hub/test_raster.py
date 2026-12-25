from unittest import TestCase
from unittest.mock import patch

from hub.raster import SCREENSHOTS, TooLarge, convert, inspect_image


class RasterTests(TestCase):
    def test_full_decode_rejects_truncated_screenshots(self):
        for kind in SCREENSHOTS:
            with self.subTest(kind=kind):
                data = convert(b'', '-size', '120x80', 'gradient:red-blue', kind + ':-')
                image = inspect_image(data)
                self.assertEqual((image.format, image.size), (kind, (120, 80)))
                image.verify()
                with self.assertRaises(ValueError):
                    inspect_image(data[:-12]).verify()

    def test_bounds_and_animation_are_checked_before_decoding(self):
        png = convert(b'', '-size', '20x20', 'xc:white', 'PNG:-')
        with patch('hub.raster.convert', side_effect=AssertionError('premature decode')):
            with self.assertRaises(TooLarge):
                inspect_image(png, max_pixels=399)
            with self.assertRaisesRegex(ValueError, 'Animated PNG'):
                inspect_image(png[:33] + b'\0\0\0\x08acTL' + bytes(12) + png[33:])
            with self.assertRaisesRegex(ValueError, 'Animated WebP'):
                inspect_image(b'RIFF' + bytes(4) + b'WEBPVP8X' + bytes(4) + b'\x02')
