from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.heatmap import PUBLIC_SEGMENT_FIELDS, render_page  # noqa: E402
from pipeline.roughness_model import ConditionFit  # noqa: E402
from pipeline.publish import (  # noqa: E402
    files_to_publish,
    publish,
    publishable_bytes,
    strip_jpeg_metadata,
)


def segment(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + (len(payload) + 2).to_bytes(2, "big") + payload


def phone_jpeg() -> bytes:
    """A JPEG shaped like an iPhone photo: EXIF with GPS, XMP, ICC profile, a comment, the image,
    and an appended preview image with its own EXIF."""
    image = segment(0xDB, b"\x00" * 65) + segment(0xC0, b"\x08\x00\x01\x00\x01\x01\x01\x11\x00")
    scan = segment(0xDA, b"\x01\x01\x00\x00\x3f\x00") + b"\x12\x34GPS-like bytes in image data\x56"
    preview = b"\xff\xd8" + segment(0xE1, b"Exif\x00\x00GPS 12.3N 45.6W") + b"\xff\xd9"
    return (
        b"\xff\xd8"
        + segment(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
        + segment(0xE1, b"Exif\x00\x00MM\x00*GPS 12.3N 45.6W")
        + segment(0xE1, b"http://ns.adobe.com/xap/1.0/\x00<x:xmpmeta/>")
        + segment(0xE2, b"ICC_PROFILE\x00\x01\x01profile")
        + segment(0xE2, b"MPF\x00\x00\x00")
        + segment(0xFE, b"shot at home")
        + image + scan + b"\xff\xd9" + preview
    )

SEGMENT = {
    "id": "10:0:f", "name": "Trail", "value_mg": 700, "class": 1, "partial": False, "pieces": [[[0, 0], [0, 0.001]]],
    "measured_mg": 650, "speed_kmh": 20.0, "passes": 1, "activities": ["ride"],
    "first_pass": "2026-12-10T20:00:00Z",
}
FIT = ConditionFit(0.8, "pooled", 2, 0)


class PublishTests(unittest.TestCase):
    def write(self, directory: Path, page: str, name: str = "index.html") -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(page, encoding="utf-8")

    def test_accepts_public_page(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir)
            public_segment = {k: SEGMENT[k] for k in PUBLIC_SEGMENT_FIELDS}
            self.write(source, render_page([public_segment], FIT, ["ride"], public=True))
            self.assertEqual([p.name for p in files_to_publish(source)], ["index.html"])

    def test_refuses_private_page(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir)
            impact = [{"at": [0, 0], "time": "2026-12-10T20:00:00Z", "speed_kmh": 20.0}]
            self.write(source, render_page([SEGMENT], FIT, ["ride"], impact))
            with self.assertRaisesRegex(ValueError, "not a public page"):
                files_to_publish(source)

    def test_refuses_missing_page_and_other_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir)
            with self.assertRaisesRegex(ValueError, "not found"):
                files_to_publish(source)
            self.write(source, render_page([], FIT, [], public=True))
            self.write(source, "x", name="ride.fit")
            with self.assertRaisesRegex(ValueError, "unexpected file type"):
                files_to_publish(source)

    def test_strips_photo_metadata(self) -> None:
        clean = strip_jpeg_metadata(phone_jpeg())
        headers = clean[: clean.find(b"\xff\xda")]
        for marker in (b"Exif", b"xap", b"GPS", b"MPF", b"shot at home"):
            self.assertNotIn(marker, headers)
        self.assertIn(b"ICC_PROFILE", clean)  # colours stay right
        self.assertIn(b"JFIF", clean)
        self.assertTrue(clean.endswith(b"\xff\xd9"))
        self.assertNotIn(b"12.3N", clean)  # the appended preview is gone too
        self.assertIn(b"GPS-like bytes in image data", clean)  # image data untouched

    def test_publishes_photos_only_stripped(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir)
            self.write(source, render_page([], FIT, [], public=True))
            (source / "sensor.jpg").write_bytes(phone_jpeg())
            self.assertEqual([p.name for p in files_to_publish(source)], ["index.html", "sensor.jpg"])
            self.assertNotIn(b"12.3N", publishable_bytes(source / "sensor.jpg"))
            (source / "sensor.jpg").write_bytes(b"not a jpeg")
            with self.assertRaisesRegex(ValueError, "not a JPEG"):
                files_to_publish(source)

    def test_uploads_only_what_changed(self) -> None:
        from pipeline.tests.test_update import MemoryBucket

        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp)
            public_segment = {k: SEGMENT.get(k) for k in PUBLIC_SEGMENT_FIELDS}
            self.write(source, render_page([public_segment], FIT, ["ride"], public=True))
            bucket = MemoryBucket()
            bucket.bucket = "randosense-web"
            self.assertEqual(publish(bucket, source, log=lambda _: None, dry_run=True), 1)
            self.assertEqual(bucket.puts, [])
            self.assertEqual(publish(bucket, source, log=lambda _: None), 1)
            self.assertEqual(publish(bucket, source, log=lambda _: None), 0)
            self.assertEqual(bucket.puts, ["index.html"])



if __name__ == "__main__":
    unittest.main()
