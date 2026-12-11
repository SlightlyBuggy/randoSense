from __future__ import annotations

import csv
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.process_activity import (  # noqa: E402
    decode_packet,
    fit_packet_columns,
    fit_semicircles_to_degrees,
    load_packet_samples,
    normalized_fit_record,
    packet_columns,
    parse_utc_timestamp,
    process_activity,
)

ROOT = Path(__file__).resolve().parents[2]
PACKET_VECTORS = ROOT / "test-vectors" / "packet-v1.csv"


class PacketDecoderTests(unittest.TestCase):
    def test_decodes_shared_packet_vectors(self) -> None:
        with PACKET_VECTORS.open(newline="", encoding="utf-8") as vector_file:
            for vector in csv.DictReader(vector_file):
                with self.subTest(sequence=vector["seq"]):
                    packet = decode_packet(vector["packet_hex"])
                    self.assertEqual(packet.sequence, int(vector["seq"]))
                    self.assertAlmostEqual(
                        packet.vibration_rms_low_g,
                        float(vector["vib_rms_low_g"]),
                    )
                    self.assertAlmostEqual(
                        packet.vibration_rms_high_g,
                        float(vector["vib_rms_high_g"]),
                    )
                    self.assertEqual(packet.imu_ok, vector["imu_ok"] == "True")
                    self.assertEqual(packet.imu_clipped, vector["imu_clipped"] == "True")
                    self.assertAlmostEqual(packet.peak_accel_g, float(vector["peak_accel_g"]))

                    for attr, key in (
                        ("wind_apparent_speed_m_s", "wind_app_speed_m_s"),
                        ("wind_apparent_direction_deg", "wind_app_dir_deg"),
                    ):
                        expected = vector[key]
                        actual = getattr(packet, attr)
                        if expected:
                            self.assertAlmostEqual(actual, float(expected))
                        else:
                            self.assertIsNone(actual)

    def test_rejects_bad_packet_size(self) -> None:
        with self.assertRaisesRegex(ValueError, "must be 12 bytes"):
            decode_packet("01 02")

    def test_rejects_unknown_version(self) -> None:
        with self.assertRaisesRegex(ValueError, "unsupported packet version"):
            decode_packet("02 2A 2C 03 AA 05 00 00 00 00 02 23")

    def test_rejects_reserved_flags(self) -> None:
        with self.assertRaisesRegex(ValueError, "reserved flag bits"):
            decode_packet("01 2A 2C 03 AA 05 00 00 00 00 0A 23")

    def test_imu_not_ok_leaves_measurements_missing(self) -> None:
        packet = decode_packet("01 2A 2C 03 AA 05 00 00 00 00 00 23")
        self.assertFalse(packet.imu_ok)
        self.assertIsNone(packet.vibration_rms_low_g)
        self.assertIsNone(packet.vibration_rms_high_g)
        self.assertIsNone(packet.peak_accel_g)


class FitNormalizationTests(unittest.TestCase):
    def test_requires_timezone_for_timestamps(self) -> None:
        with self.assertRaisesRegex(ValueError, "must include a timezone"):
            parse_utc_timestamp("2025-01-01T00:00:00")

    def test_normalizes_fit_coordinates_and_packet_columns(self) -> None:
        timestamp = parse_utc_timestamp("2025-01-01T00:00:00Z")
        native = {
            "timestamp": timestamp,
            "position_lat": 1 << 30,
            "position_long": -(1 << 30),
            "speed": 3.0,
            "enhanced_speed": 4.0,
        }
        developer = {"randoSense_vibration_rms_mg": 120.0}
        row = normalized_fit_record(native, developer)

        self.assertEqual(row["timestamp"], "2025-01-01T00:00:00Z")
        self.assertEqual(row["latitude_deg"], 90.0)
        self.assertEqual(row["longitude_deg"], -90.0)
        self.assertEqual(row["speed_m_s"], 4.0)
        self.assertEqual(row["randoSense_vibration_rms_mg"], 120.0)

        packet = decode_packet("01 2A 2C 03 AA 05 00 00 00 00 02 23")
        self.assertEqual(packet_columns(packet)["vib_rms_low_g"], 0.812)
        self.assertIsNone(packet_columns(packet)["wind_app_speed_m_s"])

    def test_reads_packet_v1_fields_recorded_in_the_fit(self) -> None:
        recorded = fit_packet_columns(
            {
                "randoSense_vib_rms_low_mg": 812,
                "randoSense_vib_rms_high_mg": 1450,
                "randoSense_peak_accel_mg": 16000,
                "randoSense_imu_clipped": 1,
                "randoSense_packet_seq": 42,
            }
        )
        self.assertEqual(recorded["vib_rms_low_g"], 0.812)
        self.assertEqual(recorded["vib_rms_high_g"], 1.45)
        self.assertEqual(recorded["peak_accel_g"], 16.0)
        self.assertIs(recorded["imu_clipped"], True)
        self.assertEqual(recorded["packet_seq"], 42)

        # FIT invalid values decode as None: no current packet.
        missing = fit_packet_columns(
            dict.fromkeys(
                ("randoSense_vib_rms_low_mg", "randoSense_vib_rms_high_mg",
                 "randoSense_peak_accel_mg", "randoSense_imu_clipped", "randoSense_packet_seq")
            )
        )
        self.assertIsNone(missing["vib_rms_low_g"])
        self.assertIsNone(missing["imu_clipped"])

        # Rides from before Packet v1 have none of the fields.
        self.assertIsNone(fit_packet_columns({"randoSense_vibration_rms_mg": 120.0}))

    def test_none_coordinates_remain_missing(self) -> None:
        self.assertIsNone(fit_semicircles_to_degrees(None))

    def test_packet_csv_rejects_duplicate_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            packet_csv = Path(temp_dir) / "packets.csv"
            packet_csv.write_text(
                "timestamp,packet_hex\n"
                "2025-01-01T00:00:00Z,01 2A 2C 03 AA 05 00 00 00 00 02 23\n"
                "2025-01-01T00:00:00Z,01 FF 78 00 31 01 7B 02 AB 09 03 0A\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "duplicate timestamp"):
                load_packet_samples(packet_csv)

    def test_process_activity_is_repeatable_and_keeps_source_hash(self) -> None:
        timestamp = parse_utc_timestamp("2025-01-01T00:00:00Z")
        second_timestamp = parse_utc_timestamp("2025-01-01T00:00:01Z")

        def field(name: str, value: object, field_type: str = "field") -> SimpleNamespace:
            return SimpleNamespace(name=name, value=value, field_type=field_type, def_num=0)

        class FakeFitDataMessage:
            def __init__(self, name: str, fields: list[SimpleNamespace]) -> None:
                self.name = name
                self.fields = fields

        frames = [
            FakeFitDataMessage(
                "record",
                [
                    field("timestamp", timestamp),
                    field("position_lat", 1 << 30),
                    field("position_long", -(1 << 30)),
                    field("speed", 3.2),
                    field("randoSense_vibration_rms_mg", 120.0, "devfield"),
                ],
            ),
            FakeFitDataMessage(
                "record",
                [field("timestamp", second_timestamp), field("speed", 3.5)],
            ),
        ]

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            fit_path = temp_path / "activity.fit"
            fit_path.write_bytes(b"unchanged FIT placeholder")
            packet_csv = temp_path / "packets.csv"
            packet_csv.write_text(
                "timestamp,packet_hex\n"
                "2025-01-01T00:00:00Z,01 2A 2C 03 AA 05 00 00 00 00 02 23\n",
                encoding="utf-8",
            )

            def fake_reader(path: Path):
                self.assertEqual(path, fit_path)
                return nullcontext(iter(frames))

            with (
                patch("pipeline.process_activity.fitdecode.FitDataMessage", FakeFitDataMessage),
                patch("pipeline.process_activity.fitdecode.FitReader", side_effect=fake_reader),
            ):
                first_run = process_activity(
                    fit_path, packet_csv, temp_path / "out", "test-activity"
                )
                second_run = process_activity(
                    fit_path, packet_csv, temp_path / "out", "test-activity"
                )

            self.assertEqual(first_run, second_run)
            self.assertEqual(fit_path.read_bytes(), b"unchanged FIT placeholder")
            table_path = first_run / "silver_records.csv"
            with table_path.open(newline="", encoding="utf-8") as output_file:
                rows = list(csv.DictReader(output_file))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["vib_rms_low_g"], "0.812")
            self.assertEqual(rows[0]["randoSense_vibration_rms_mg"], "120.0")
            self.assertEqual(rows[1]["packet_seq"], "")

            packet_csv.write_text(
                "timestamp,packet_hex\n"
                "2025-01-01T00:00:00Z,01 FF 78 00 31 01 7B 02 AB 09 03 0A\n",
                encoding="utf-8",
            )
            with (
                patch("pipeline.process_activity.fitdecode.FitDataMessage", FakeFitDataMessage),
                patch("pipeline.process_activity.fitdecode.FitReader", side_effect=fake_reader),
            ):
                changed_run = process_activity(
                    fit_path, packet_csv, temp_path / "out", "test-activity"
                )
            self.assertNotEqual(first_run, changed_run)


if __name__ == "__main__":
    unittest.main()
