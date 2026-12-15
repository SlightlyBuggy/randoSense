from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.heatmap import PUBLIC_SEGMENT_FIELDS, SpeedFit, render_page  # noqa: E402
from pipeline.publish import files_to_publish, load_credentials  # noqa: E402

SEGMENT = {
    "id": "10:0:f", "name": "Trail", "value_mg": 700, "class": 1, "partial": False, "pieces": [[[0, 0], [0, 0.001]]],
    "measured_mg": 650, "speed_kmh": 20.0, "passes": 1, "activities": ["ride"],
    "first_pass": "2026-12-10T20:00:00Z",
}
FIT = SpeedFit(0.8, "pooled", 2, 0)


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

    def test_credentials_from_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "cloudflare.env"
            path.write_text("CLOUDFLARE_API_TOKEN=tok\nCLOUDFLARE_ACCOUNT_ID='acct'\n", encoding="utf-8")
            saved = {k: os.environ.pop(k, None) for k in ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID")}
            try:
                self.assertEqual(load_credentials(path), ("acct", "tok"))
            finally:
                for k, v in saved.items():
                    if v is not None:
                        os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
