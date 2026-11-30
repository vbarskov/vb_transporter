"""Inspect and stage store images from existing project files. No screen access."""
from __future__ import annotations

import hashlib
import os
import struct
import tempfile
import zlib
from pathlib import Path

# Offline checks for common placements. Apple additionally provides a live
# appAssetLibraryRefData catalog for new placement groups.
APPLE_SIZES = {
    "APP_IPHONE_67": {(1260, 2736), (1290, 2796), (1320, 2868)},
    "APP_IPHONE_65": {(1242, 2688), (1284, 2778)},
    "APP_IPHONE_61": {(1179, 2556), (1206, 2622)},
    "APP_IPHONE_58": {(1125, 2436), (1170, 2532), (1080, 2340)},
    "APP_IPHONE_55": {(1242, 2208)}, "APP_IPHONE_47": {(750, 1334)},
    "APP_IPHONE_40": {(640, 1096), (640, 1136), (600, 1136)},
    "APP_IPHONE_35": {(640, 920), (640, 960), (600, 960)},
    "APP_IPAD_PRO_3GEN_129": {(2048, 2732), (2064, 2752)},
    "APP_IPAD_PRO_129": {(2048, 2732)},
    "APP_IPAD_PRO_3GEN_11": {(1488, 2266), (1512, 2316), (1668, 2420), (1668, 2388), (1640, 2360)},
    "APP_IPAD_105": {(1668, 2224)},
    "APP_IPAD_97": {(1536, 2048), (1536, 2008), (1496, 2048), (768, 1024), (768, 1004), (748, 1024)},
    "APP_DESKTOP": {(800, 1280), (900, 1440), (1600, 2560), (1800, 2880)},
    "APP_APPLE_TV": {(1080, 1920), (2160, 3840)}, "APP_APPLE_VISION_PRO": {(2160, 3840)},
    "APP_WATCH_ULTRA": {(410, 502), (422, 514)}, "APP_WATCH_SERIES_10": {(416, 496)},
    "APP_WATCH_SERIES_7": {(396, 484)}, "APP_WATCH_SERIES_4": {(368, 448)},
    "APP_WATCH_SERIES_3": {(312, 390)},
}
APPLE_PROFILE_SIZES = {
    "IPHONE_DYNAMIC_ISLAND_LARGE_PROFILE": APPLE_SIZES["APP_IPHONE_67"],
    "MAC_PROFILE": APPLE_SIZES["APP_DESKTOP"],
}
GOOGLE_SCREENSHOTS = {"phoneScreenshots", "sevenInchScreenshots", "tenInchScreenshots"}
MAX_IMAGE_BYTES = 128 * 1024 * 1024


def _png_length(width, height, bits, interlace):
    # Each Adam7 pass has its own scanlines and per-line filter byte.
    passes = ((0, 0, 1, 1),) if not interlace else (
        (0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
        (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))
    total = 0
    for x, y, dx, dy in passes:
        if width > x and height > y:
            columns = (width - x + dx - 1) // dx
            rows = (height - y + dy - 1) // dy
            total += ((bits * columns + 7) // 8 + 1) * rows
    return total


def _png(data):
    pos = 8
    header = None
    pixel_bytes = 0
    stream = zlib.decompressobj()
    transparent = False
    while pos + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, pos)
        end = pos + 8 + size
        if end + 4 > len(data):
            break
        body = memoryview(data)[pos + 8:end]
        crc, = struct.unpack_from(">I", data, end)
        if zlib.crc32(body, zlib.crc32(kind)) != crc:
            raise ValueError("PNG checksum mismatch")
        if header is None:
            if kind != b"IHDR" or size != 13:
                raise ValueError("Invalid PNG header")
            width, height, depth, color, comp, filt, interlace = struct.unpack(">IIBBBBB", body)
            if not width or not height or color not in {0, 2, 3, 4, 6} or comp or filt or interlace > 1:
                raise ValueError("Invalid PNG image properties")
            header = {"width": width, "height": height, "bitDepth": depth,
                      "channels": {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color], "format": "png"}
            allowed_depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
            if depth not in allowed_depths[color]:
                raise ValueError("Invalid PNG bit depth")
            expected = _png_length(width, height, depth * header["channels"], interlace)
            if expected > 512 * 1024 * 1024:
                raise ValueError("Decoded PNG exceeds the 512 MiB inspection limit")
            transparent = color in {4, 6}
        elif kind == b"tRNS":
            transparent = True
        elif kind == b"IDAT" and size:
            try:
                while body:
                    pixel_bytes += len(stream.decompress(body, 1024 * 1024))
                    if pixel_bytes > expected or stream.unused_data:
                        raise ValueError("Invalid PNG pixel payload")
                    body = stream.unconsumed_tail
            except zlib.error as exc:
                raise ValueError("Invalid PNG pixel compression") from exc
        elif kind == b"IEND" and not size and stream.eof and pixel_bytes == expected and end + 4 == len(data):
            return {**header, "alpha": transparent}
        pos = end + 4
    raise ValueError("Incomplete PNG image")


def _jpeg(data):
    if not data.endswith(b"\xff\xd9"):
        raise ValueError("Incomplete JPEG image")
    pos = 2
    header = None
    while pos < len(data) - 2 and data[pos] == 255:
        while pos < len(data) and data[pos] == 255:
            pos += 1
        if pos + 3 > len(data):
            break
        marker = data[pos]
        size = int.from_bytes(data[pos + 1:pos + 3], "big")
        end = pos + 1 + size
        if size < 2 or end > len(data):
            break
        if marker in (0xC0, 0xC1, 0xC2) and size >= 11:
            depth, height, width, channels = struct.unpack_from(">BHHB", data, pos + 3)
            if width and height and channels and size == 8 + 3 * channels:
                header = {"width": width, "height": height, "bitDepth": depth,
                          "channels": channels, "format": "jpeg", "alpha": False}
        if header and marker == 0xDA and size >= 8 and end < len(data) - 2:
            return header
        pos = end
    raise ValueError("Missing JPEG frame or image data")


def inspect_asset(path: Path) -> dict:
    """Read dimensions, color mode, structural integrity and a byte fingerprint."""
    path = Path(path)
    if not path.is_file() or path.stat().st_size > MAX_IMAGE_BYTES:
        raise ValueError("Expected a regular image file up to 128 MiB")
    data = path.read_bytes()
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        info = _png(data)
    elif data.startswith(b"\xff\xd8"):
        info = _jpeg(data)
    else:
        raise ValueError("Expected PNG or JPEG image content")
    return {**info, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def _check(info, platform, kind):
    width, height = info["width"], info["height"]
    small, large = sorted((width, height))
    if platform == "apple":
        sizes = APPLE_SIZES.get(kind.removeprefix("IMESSAGE_")) or APPLE_PROFILE_SIZES.get(kind)
        if sizes and (small, large) not in sizes:
            return [f"{width}×{height} is outside the supported dimensions for {kind}"]
        if kind in {"MAC_PROFILE", "APP_DESKTOP", "APP_APPLE_TV", "APP_APPLE_VISION_PRO"} and width < height:
            return [f"{kind} screenshots must be landscape"]
        if kind.startswith("APP_WATCH_") and width > height:
            return ["Watch screenshots must be portrait"]
        if not sizes and kind not in {"reviewScreenshot", "iapReviewScreenshot"} and not kind.endswith("_PROFILE"):
            return [f"Unsupported Apple placement {kind}"]
        if info["alpha"] or info["channels"] != 3:
            return ["Use a flattened RGB image"]
        return []
    if platform != "google":
        return [f"Unknown platform {platform}"]
    if kind == "icon":
        if ((width, height) != (512, 512) or info["format"] != "png" or
                info["channels"] != 4 or info["bitDepth"] != 8 or info["bytes"] > 1024 * 1024):
            return ["Play icon requires 512×512, 32-bit RGBA PNG, at most 1024 KB"]
        return []
    if info["format"] == "png" and (info["alpha"] or info["channels"] != 3 or info["bitDepth"] != 8):
        return ["Use a 24-bit RGB PNG without alpha, or JPEG"]
    if kind == "featureGraphic":
        return [] if (width, height) == (1024, 500) else ["Play feature graphic requires 1024×500"]
    if kind == "tvBanner":
        return [] if (width, height) == (1280, 720) else ["Play TV banner requires 1280×720"]
    if kind == "wearScreenshots":
        return [] if 384 <= width == height <= 3840 else ["Wear screenshot requires a square image, 384–3840px"]
    if kind == "tvScreenshots":
        return [] if 320 <= small <= large <= 3840 else ["Play TV screenshot sides must be 320–3840px"]
    if kind in GOOGLE_SCREENSHOTS:
        if kind == "phoneScreenshots" and info["bytes"] > 8 * 1024 * 1024:
            return ["Play phone screenshot exceeds 8 MB"]
        if small < 320 or large > 3840 or 10 * large > 23 * small:
            return ["Play phone/tablet screenshots require 320–3840 pixels, maximum aspect ratio 2.3:1"]
        return []
    return [f"Unsupported Google Play image type {kind}"]


def validate_asset(path: Path, platform: str, kind: str) -> list[str]:
    """Return actionable errors. Current Apple profile details are checked live by the store."""
    try:
        return _check(inspect_asset(path), platform, kind)
    except (OSError, ValueError) as exc:
        return [str(exc)]


def _render(source, destination, size, kind):
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise ValueError("Image conversion requires Pillow (python3 -m pip install Pillow)") from exc
    with Image.open(source) as original:
        frame = ImageOps.exif_transpose(original)
        if size:
            w, h = size
            if min(size) < 1 or max(size) > 8192 or w * frame.height != h * frame.width:
                raise ValueError("Choose positive dimensions up to 8192px with the original aspect ratio")
            frame = frame.resize(size, Image.Resampling.LANCZOS)
        if kind == "icon":
            frame = frame.convert("RGBA")
        else:
            layer = frame.convert("RGBA")
            if layer.getchannel("A").getextrema()[0] < 255:
                raise ValueError("Source contains transparent pixels; supply the intended opaque background")
            frame = layer.convert("RGB")
        fmt = "PNG" if destination.suffix.lower() == ".png" else "JPEG"
        frame.save(destination, format=fmt, **({"quality": 95} if fmt == "JPEG" else {}))


def prepare_asset(source: Path, destination: Path, platform: str, kind: str,
                  size: tuple[int, int] | None = None) -> dict:
    """Stage a copy, optionally converting color or resizing without cropping or stretching."""
    source, destination = Path(source), Path(destination)
    original = inspect_asset(source)
    extensions = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg"}
    target = extensions.get(destination.suffix.lower())
    if not target or (kind == "icon" and target != "png"):
        raise ValueError("Choose a PNG destination for icons or a PNG/JPEG destination for other images")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as folder:
        staged = Path(folder) / ("asset" + destination.suffix)
        if not size and original["format"] == target and not _check(original, platform, kind):
            staged.write_bytes(source.read_bytes())
        else:
            _render(source, staged, size, kind)
        info = inspect_asset(staged)
        errors = _check(info, platform, kind)
        if errors:
            raise ValueError(", ".join(errors))
        try:
            os.link(staged, destination)
        except FileExistsError:
            if destination.is_symlink() or not destination.is_file() or hashlib.sha256(destination.read_bytes()).hexdigest() != info["sha256"]:
                raise FileExistsError(f"Destination already exists with different content: {destination}") from None
        return info
