#!/usr/bin/env python3
"""Merge Packet v1 samples with timestamped FIT records without modifying source files."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import struct
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import fitdecode

# Bump when silver_records.csv or manifest.json change shape.
MANIFEST_SCHEMA_VERSION = 2
PACKET_FORMAT = struct.Struct("<BBHHHHBB")
PACKET_VERSION = 1
FLAG_WIND_VALID = 1 << 0
FLAG_IMU_OK = 1 << 1
FLAG_IMU_CLIPPED = 1 << 2
RESERVED_FLAGS = 0xF8
# Developer fields the Connect IQ field writes from Packet v1 (docs/packet-spec.md). FIT invalid
# values decode as None.
FIT_VIB_LOW_MG = "randoSense_vib_rms_low_mg"
FIT_VIB_HIGH_MG = "randoSense_vib_rms_high_mg"
FIT_PEAK_MG = "randoSense_peak_accel_mg"
FIT_CLIPPED = "randoSense_imu_clipped"
FIT_SEQ = "randoSense_packet_seq"

FIT_COLUMNS = (
    "timestamp",
    "latitude_deg",
    "longitude_deg",
    "distance_m",
    "speed_m_s",
    "altitude_m",
    "heart_rate_bpm",
    "power_w",
    "cadence_rpm",
    "temperature_c",
)
PACKET_COLUMNS = (
    "packet_seq",
    "vib_rms_low_g",
    "vib_rms_high_g",
    "wind_app_speed_m_s",
    "wind_app_dir_deg",
    "imu_ok",
    "imu_clipped",
    "peak_accel_g",
)
ACTIVITY_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
GARMIN_FIT_NAME_PATTERN = re.compile(r"(\d+)_ACTIVITY", re.IGNORECASE)


@dataclass(frozen=True)
class SensorPacket:
    sequence: int
    vibration_rms_low_g: float | None
    vibration_rms_high_g: float | None
    wind_apparent_speed_m_s: float | None
    wind_apparent_direction_deg: float | None
    imu_ok: bool
    imu_clipped: bool
    peak_accel_g: float | None


def decode_packet(packet_hex: str) -> SensorPacket:
    """Decode one Packet v1 hex string and convert scaled values to real units."""
    try:
        payload = bytes.fromhex(packet_hex)
    except ValueError as error:
        raise ValueError(f"invalid packet hex: {error}") from error

    if len(payload) != PACKET_FORMAT.size:
        raise ValueError(
            f"Packet v1 must be {PACKET_FORMAT.size} bytes; got {len(payload)}"
        )

    (
        version,
        sequence,
        vibration_low_mg,
        vibration_high_mg,
        wind_speed_cm_s,
        wind_dir_tenths,
        flags,
        peak_tenths_g,
    ) = PACKET_FORMAT.unpack(payload)
    if version != PACKET_VERSION:
        raise ValueError(f"unsupported packet version: {version}")
    if flags & RESERVED_FLAGS:
        raise ValueError(f"reserved flag bits must be zero; got 0x{flags:02x}")

    wind_valid = bool(flags & FLAG_WIND_VALID)
    imu_ok = bool(flags & FLAG_IMU_OK)
    return SensorPacket(
        sequence=sequence,
        vibration_rms_low_g=vibration_low_mg / 1000.0 if imu_ok else None,
        vibration_rms_high_g=vibration_high_mg / 1000.0 if imu_ok else None,
        wind_apparent_speed_m_s=wind_speed_cm_s / 100.0 if wind_valid else None,
        wind_apparent_direction_deg=wind_dir_tenths / 10.0 if wind_valid else None,
        imu_ok=imu_ok,
        imu_clipped=bool(flags & FLAG_IMU_CLIPPED),
        peak_accel_g=peak_tenths_g / 10.0 if imu_ok else None,
    )


def parse_utc_timestamp(value: str) -> datetime:
    """Parse an ISO-8601 timestamp that includes a timezone and normalize it to UTC."""
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(f"invalid ISO-8601 timestamp {value!r}") from error

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"timestamp must include a timezone: {value!r}")
    return parsed.astimezone(timezone.utc)


def format_utc_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def load_packet_samples(path: Path) -> dict[datetime, SensorPacket]:
    samples: dict[datetime, SensorPacket] = {}
    with path.open(newline="", encoding="utf-8") as packet_file:
        reader = csv.DictReader(packet_file)
        if reader.fieldnames is None or not {"timestamp", "packet_hex"}.issubset(reader.fieldnames):
            raise ValueError("packet CSV must have 'timestamp' and 'packet_hex' columns")

        for line_number, row in enumerate(reader, start=2):
            try:
                timestamp = parse_utc_timestamp(row["timestamp"] or "")
                packet = decode_packet(row["packet_hex"] or "")
            except ValueError as error:
                raise ValueError(f"{path}:{line_number}: {error}") from error

            if timestamp in samples:
                raise ValueError(
                    f"{path}:{line_number}: duplicate timestamp "
                    f"{format_utc_timestamp(timestamp)}"
                )
            samples[timestamp] = packet
    if not samples:
        raise ValueError(f"{path} contains no packet samples")
    return samples


def fit_field_values(frame: fitdecode.FitDataMessage) -> tuple[dict[str, Any], dict[str, Any]]:
    native: dict[str, Any] = {}
    developer: dict[str, Any] = {}
    for field in frame.fields:
        if getattr(field, "field_type", None) == "devfield":
            name = field.name or f"dev_{field.def_num}"
            developer[name] = field.value
        else:
            native[field.name] = field.value
    return native, developer


def fit_record_timestamp(native_fields: dict[str, Any]) -> datetime:
    timestamp = native_fields.get("timestamp")
    if not isinstance(timestamp, datetime) or timestamp.tzinfo is None:
        raise ValueError(f"FIT record has no timezone-aware timestamp: {timestamp!r}")
    return timestamp.astimezone(timezone.utc)


def fit_semicircles_to_degrees(value: Any) -> float | None:
    if value is None:
        return None
    return float(value) * 180.0 / (2**31)


def normalized_fit_record(
    native_fields: dict[str, Any],
    developer_fields: dict[str, Any],
) -> dict[str, Any]:
    timestamp = fit_record_timestamp(native_fields)
    speed = native_fields.get("enhanced_speed")
    if speed is None:
        speed = native_fields.get("speed")
    altitude = native_fields.get("enhanced_altitude")
    if altitude is None:
        altitude = native_fields.get("altitude")

    row: dict[str, Any] = {
        "timestamp": format_utc_timestamp(timestamp),
        "latitude_deg": fit_semicircles_to_degrees(native_fields.get("position_lat")),
        "longitude_deg": fit_semicircles_to_degrees(native_fields.get("position_long")),
        "distance_m": native_fields.get("distance"),
        "speed_m_s": speed,
        "altitude_m": altitude,
        "heart_rate_bpm": native_fields.get("heart_rate"),
        "power_w": native_fields.get("power"),
        "cadence_rpm": native_fields.get("cadence"),
        "temperature_c": native_fields.get("temperature"),
    }
    row.update(developer_fields)
    return row


def packet_columns(packet: SensorPacket | None) -> dict[str, Any]:
    if packet is None:
        return dict.fromkeys(PACKET_COLUMNS)
    return {
        "packet_seq": packet.sequence,
        "vib_rms_low_g": packet.vibration_rms_low_g,
        "vib_rms_high_g": packet.vibration_rms_high_g,
        "wind_app_speed_m_s": packet.wind_apparent_speed_m_s,
        "wind_app_dir_deg": packet.wind_apparent_direction_deg,
        "imu_ok": packet.imu_ok,
        "imu_clipped": packet.imu_clipped,
        "peak_accel_g": packet.peak_accel_g,
    }


def fit_packet_columns(developer_fields: dict[str, Any]) -> dict[str, Any] | None:
    """Packet columns from the Connect IQ field's Packet v1 developer fields, if recorded.

    Returns None when the record has none of them. A record whose fields are all invalid (no
    current packet, or the IMU not sampling) gives empty measurement columns.
    """
    names = (FIT_VIB_LOW_MG, FIT_VIB_HIGH_MG, FIT_PEAK_MG, FIT_CLIPPED, FIT_SEQ)
    if not any(name in developer_fields for name in names):
        return None

    def g(name: str) -> float | None:
        value = developer_fields.get(name)
        return None if value is None else float(value) / 1000.0

    clipped = developer_fields.get(FIT_CLIPPED)
    columns = dict.fromkeys(PACKET_COLUMNS)
    columns.update(
        packet_seq=developer_fields.get(FIT_SEQ),
        vib_rms_low_g=g(FIT_VIB_LOW_MG),
        vib_rms_high_g=g(FIT_VIB_HIGH_MG),
        peak_accel_g=g(FIT_PEAK_MG),
        imu_clipped=None if clipped is None else bool(clipped),
    )
    return columns


def inspect_fit(path: Path) -> tuple[int, set[datetime], set[str]]:
    record_count = 0
    record_timestamps: set[datetime] = set()
    developer_names: set[str] = set()
    with fitdecode.FitReader(path) as fit_file:
        for frame in fit_file:
            if not isinstance(frame, fitdecode.FitDataMessage) or frame.name != "record":
                continue
            native, developer = fit_field_values(frame)
            record_timestamps.add(fit_record_timestamp(native))
            developer_names.update(developer)
            record_count += 1

    if record_count == 0:
        raise ValueError(f"{path} contains no FIT record messages")
    conflicting_names = developer_names & (set(FIT_COLUMNS) | set(PACKET_COLUMNS))
    if conflicting_names:
        raise ValueError(
            "FIT developer field names conflict with normalized columns: "
            + ", ".join(sorted(conflicting_names))
        )
    return record_count, record_timestamps, developer_names


def iter_fit_records(path: Path) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    with fitdecode.FitReader(path) as fit_file:
        for frame in fit_file:
            if isinstance(frame, fitdecode.FitDataMessage) and frame.name == "record":
                yield fit_field_values(frame)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_hashes(fit_path: Path, packet_csv: Path | None) -> tuple[str, str | None, str]:
    """Return the FIT hash, packet CSV hash, and the combined content hash of a run."""
    fit_hash = sha256_file(fit_path)
    packet_hash = sha256_file(packet_csv) if packet_csv is not None else None
    run_digest = hashlib.sha256()
    run_digest.update(bytes.fromhex(fit_hash))
    run_digest.update(bytes.fromhex(packet_hash) if packet_hash is not None else b"no-packet-csv")
    return fit_hash, packet_hash, run_digest.hexdigest()


def run_directory_path(output_root: Path, activity_id: str, content_hash: str) -> Path:
    return output_root / f"{activity_id}-{content_hash}"


def default_activity_id(fit_path: Path) -> str:
    """Activity ID from a FIT filename; Garmin's ``<id>_ACTIVITY.fit`` becomes ``<id>``."""
    match = GARMIN_FIT_NAME_PATTERN.fullmatch(fit_path.stem)
    return match.group(1) if match else fit_path.stem


def process_activity(
    fit_path: Path,
    packet_csv: Path | None,
    output_root: Path,
    activity_id: str,
) -> Path:
    if not ACTIVITY_ID_PATTERN.fullmatch(activity_id):
        raise ValueError(
            "activity ID may contain only letters, digits, dot, underscore, and hyphen"
        )

    packet_samples = load_packet_samples(packet_csv) if packet_csv is not None else {}
    record_count, record_timestamps, developer_names = inspect_fit(fit_path)

    unmatched = sorted(set(packet_samples) - record_timestamps)
    if unmatched:
        first_unmatched = format_utc_timestamp(unmatched[0])
        raise ValueError(
            f"{len(unmatched)} packet timestamp(s) do not exactly match FIT records; "
            f"first unmatched timestamp: {first_unmatched}"
        )

    fit_hash, packet_hash, content_hash = source_hashes(fit_path, packet_csv)
    run_directory = run_directory_path(output_root, activity_id, content_hash)
    run_directory.mkdir(parents=True, exist_ok=True)

    table_path = run_directory / "silver_records.csv"
    columns = list(FIT_COLUMNS) + sorted(developer_names) + list(PACKET_COLUMNS)
    matched_count = 0
    with table_path.open("w", newline="", encoding="utf-8") as output_file:
        writer = csv.DictWriter(output_file, fieldnames=columns)
        writer.writeheader()
        for native_fields, developer_fields in iter_fit_records(fit_path):
            row = normalized_fit_record(native_fields, developer_fields)
            timestamp = fit_record_timestamp(native_fields)
            packet = packet_samples.get(timestamp)
            recorded = fit_packet_columns(developer_fields)
            if packet is not None:
                if recorded is not None:
                    raise ValueError(
                        f"{format_utc_timestamp(timestamp)}: the FIT record already holds "
                        "Packet v1 fields; a packet sidecar is only for FIT files without them"
                    )
                matched_count += 1
                row.update(packet_columns(packet))
            else:
                row.update(recorded or packet_columns(None))
            writer.writerow(row)

    manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "activity_id": activity_id,
        "source_fit": fit_path.name,
        "source_fit_sha256": fit_hash,
        "packet_samples_csv": packet_csv.name if packet_csv is not None else None,
        "packet_samples_sha256": packet_hash,
        "content_sha256": content_hash,
        "fit_record_count": record_count,
        "packet_sample_count": len(packet_samples),
        "matched_packet_count": matched_count,
    }
    (run_directory / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return run_directory


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fit_file", type=Path, help="original Garmin FIT activity file")
    parser.add_argument(
        "--packets-csv",
        type=Path,
        help="optional timestamped Packet v1 CSV sidecar",
    )
    parser.add_argument(
        "--activity-id",
        help="activity ID (default: the Garmin activity number or the FIT filename stem)",
    )
    parser.add_argument("--output-dir", type=Path, default=Path("pipeline/output"))
    args = parser.parse_args(argv)

    activity_id = args.activity_id or default_activity_id(args.fit_file)
    try:
        run_directory = process_activity(
            args.fit_file,
            args.packets_csv,
            args.output_dir,
            activity_id,
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))

    print(f"Processed {args.fit_file.name} into {run_directory}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
