import struct
import tempfile
import unittest
import zlib
import importlib.util
from pathlib import Path

from transporter.assets import inspect_asset, prepare_asset, validate_asset


def png(width, height, rgba=False):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    row = b"\x00" + bytes(width * (4 if rgba else 3))
    return (b"\x89PNG\r\n\x1a\n" +
            chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6 if rgba else 2, 0, 0, 0)) +
            chunk(b"IDAT", zlib.compress(row * height)) + chunk(b"IEND", b""))


class AssetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.capture = self.root / "screen.png"

    def test_checks_image_content_and_placement(self):
        self.capture.write_bytes(png(1290, 2796))
        info = inspect_asset(self.capture)
        self.assertEqual((info["width"], info["height"], info["format"]), (1290, 2796, "png"))
        for group in ("APP_IPHONE_67", "IPHONE_DYNAMIC_ISLAND_LARGE_PROFILE"):
            self.assertEqual(validate_asset(self.capture, "apple", group), [])
        self.assertEqual(validate_asset(self.capture, "google", "phoneScreenshots"), [])
        self.assertTrue(validate_asset(self.capture, "apple", "APP_IPHONE_61"))

    def test_copy_is_idempotent_and_conflicts_preserve_existing_file(self):
        self.capture.write_bytes(png(1024, 500))
        dest = self.root / "out" / "feature.png"
        result = prepare_asset(self.capture, dest, "google", "featureGraphic")
        self.assertEqual(result, prepare_asset(self.capture, dest, "google", "featureGraphic"))
        self.assertEqual(dest.read_bytes(), self.capture.read_bytes())
        dest.write_bytes(b"keep me")
        with self.assertRaises((FileExistsError, ValueError)):
            prepare_asset(self.capture, dest, "google", "featureGraphic")
        self.assertEqual(dest.read_bytes(), b"keep me")

    def test_rejects_fake_images_and_impossible_layouts(self):
        self.capture.write_bytes(png(1024, 500)[:-8])
        self.assertTrue(validate_asset(self.capture, "google", "featureGraphic"))
        self.capture.write_bytes(png(512, 512, rgba=True))
        self.assertEqual(validate_asset(self.capture, "google", "icon"), [])
        self.assertTrue(validate_asset(self.capture, "google", "phoneScreenshots"))

        self.capture.write_bytes(png(321, 2000))
        self.assertTrue(validate_asset(self.capture, "google", "phoneScreenshots"))

    def test_tv_and_watch_groups_require_device_specific_dimensions(self):
        self.capture.write_bytes(png(1280, 720))
        self.assertEqual(validate_asset(self.capture, "google", "tvBanner"), [])
        self.assertEqual(validate_asset(self.capture, "google", "tvScreenshots"), [])
        self.assertTrue(validate_asset(self.capture, "google", "wearScreenshots"))
        self.capture.write_bytes(png(384, 384))
        self.assertEqual(validate_asset(self.capture, "google", "wearScreenshots"), [])
        self.capture.write_bytes(png(410, 502))
        self.assertEqual(validate_asset(self.capture, "apple", "APP_WATCH_ULTRA"), [])

    def test_invalid_compressed_payload_with_valid_png_checksums(self):
        data = bytearray(png(512, 512))
        data[41] = 0
        size = struct.unpack_from(">I", data, 33)[0]
        struct.pack_into(">I", data, 41 + size, zlib.crc32(data[37:41 + size]))
        self.capture.write_bytes(data)
        self.assertTrue(validate_asset(self.capture, "google", "phoneScreenshots"))

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow not installed")
    def test_resize_keeps_aspect_and_prepares_rgb_from_opaque_rgba(self):
        from PIL import Image
        Image.new("RGBA", (2048, 1000), (40, 60, 90, 255)).save(self.capture)
        dest = self.root / "out.jpg"
        info = prepare_asset(self.capture, dest, "google", "featureGraphic", (1024, 500))
        self.assertEqual((info["format"], info["width"], info["height"]), ("jpeg", 1024, 500))
        with self.assertRaisesRegex(ValueError, "aspect ratio"):
            prepare_asset(self.capture, self.root / "wrong.png", "google", "icon", (512, 512))
        self.assertFalse((self.root / "wrong.png").exists())
