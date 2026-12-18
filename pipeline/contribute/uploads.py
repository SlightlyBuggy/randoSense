"""Contributor uploads: check a FIT file, then keep it in the contributor bucket.

A file is stored only if it is a whole, intact FIT activity (its CRC checked) recorded with
the randoSense Connect IQ field (at least one record carries a ``randoSense_*`` developer field),
so unrelated rides never land with us. Garmin Connect's "Export Original" gives a ZIP holding
the FIT file; ZIPs are opened here, so contributors can drop either.

Each ride's ID is the FIT file's creation time (``file_id.time_created``, UTC, as
``20261221T150000Z``), so uploading the same ride again, from Garmin Connect or straight off the
Edge, lands on the same ride and the newest upload wins. Layout and activity IDs:
``pipeline.contrib``.
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import fitdecode

from pipeline import contrib

MAX_FILE_BYTES = 50 * 1024 * 1024  # a 90-hour brevet at 1 s records is about 30 MB
MAX_FILES_PER_UPLOAD = 10
DAILY_LIMIT = 20  # files stored per contributor in any 24 hours
DEVELOPER_PREFIX = "randoSense_"
FIT_SIGNATURE_OFFSET = 8
RECORDS_TO_FIND_FIELD = 100  # records read looking for a randoSense field before giving up


class Rejected(Exception):
    """The file is not stored; the message is shown to the contributor."""


@dataclass(frozen=True)
class CheckedRide:
    ride_id: str
    started: datetime
    data: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


def ride_id_for(time_created: datetime) -> str:
    return time_created.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _crc_table() -> tuple[int, ...]:
    table = []
    for byte in range(256):
        crc = byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
        table.append(crc)
    return tuple(table)


CRC_TABLE = _crc_table()


def fit_crc(data: bytes) -> int:
    """FIT's CRC-16; over a whole file (its CRC included) it is 0 when the file is intact."""
    crc = 0
    for byte in data:
        crc = (crc >> 8) ^ CRC_TABLE[(crc ^ byte) & 0xFF]
    return crc


def check_fit(data: bytes) -> CheckedRide:
    """The ride in a FIT file, or Rejected.

    The whole file is checked once against its CRC (about 3 s for 30 MB), then parsed only as far
    as its file ID and the first record with a randoSense field: the Connect IQ field writes its
    fields into every record, so a file whose first records have none was not recorded with it.
    """
    if len(data) > MAX_FILE_BYTES:
        raise Rejected(f"larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
    if len(data) < 14 or data[FIT_SIGNATURE_OFFSET:FIT_SIGNATURE_OFFSET + 4] != b".FIT":
        raise Rejected("not a FIT file")
    header_size, data_size = data[0], int.from_bytes(data[4:8], "little")
    if header_size not in (12, 14) or header_size + data_size + 2 != len(data):
        raise Rejected("not a whole FIT file (incomplete or more than one file)")
    if fit_crc(data) != 0:
        raise Rejected("the file is damaged (its checksum does not match)")
    created: datetime | None = None
    is_activity = False
    has_field = False
    records = 0
    try:
        with fitdecode.FitReader(io.BytesIO(data), check_crc=fitdecode.CrcCheck.DISABLED,
                                 error_handling=fitdecode.ErrorHandling.RAISE) as reader:
            for frame in reader:
                if not isinstance(frame, fitdecode.FitDataMessage):
                    continue
                if frame.name == "file_id" and created is None:
                    is_activity = _value(frame, "type") in ("activity", 4)
                    value = _value(frame, "time_created")
                    created = value if isinstance(value, datetime) else None
                elif frame.name == "record":
                    records += 1
                    has_field = any(getattr(f, "field_type", None) == "devfield"
                                    and str(f.name or "").startswith(DEVELOPER_PREFIX) for f in frame.fields)
                    if has_field or records >= RECORDS_TO_FIND_FIELD:
                        break
    except Exception as error:  # noqa: BLE001 - fitdecode raises many kinds on a malformed file
        raise Rejected("not a readable FIT file") from error
    if not is_activity:
        raise Rejected("not an activity file")
    if created is None:
        raise Rejected("the file has no creation time")
    if not has_field:
        raise Rejected("not recorded with the randoSense field (no randoSense data in it)")
    return CheckedRide(ride_id_for(created), created.astimezone(timezone.utc), data)


def _value(frame: Any, name: str) -> Any:
    return frame.get_value(name) if frame.has_field(name) else None


def fit_files(name: str, data: bytes) -> Iterator[tuple[str, bytes]]:
    """(name, bytes) of each FIT file in an upload: the file itself, or the FIT files in a ZIP."""
    if not data.startswith(b"PK"):
        yield name, data
        return
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        members = [m for m in archive.infolist() if not m.is_dir() and m.filename.lower().endswith(".fit")]
    except zipfile.BadZipFile as error:
        raise Rejected("not a readable ZIP file") from error
    if not members:
        raise Rejected("the ZIP holds no FIT file")
    if len(members) > MAX_FILES_PER_UPLOAD:
        raise Rejected(f"the ZIP holds more than {MAX_FILES_PER_UPLOAD} FIT files")
    for member in members:
        if member.file_size > MAX_FILE_BYTES:
            raise Rejected(f"{member.filename} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
        with archive.open(member) as handle:
            content = handle.read(MAX_FILE_BYTES + 1)  # never trust the declared size alone
        if len(content) > MAX_FILE_BYTES:
            raise Rejected(f"{member.filename} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
        yield f"{name}: {Path(member.filename).name}", content


@dataclass(frozen=True)
class StoredRide:
    ride_id: str
    uploaded: datetime
    size: int

    @property
    def started(self) -> datetime:
        return datetime.strptime(self.ride_id, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)


def _parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


class RideStore:
    """One contributor's rides in the contributor bucket."""

    def __init__(self, bucket: Any, contributor: int) -> None:
        if contributor == contrib.OWNER:
            raise Rejected("your rides come from Garmin Connect automatically; there is nothing to upload")
        self.bucket = bucket
        self.contributor = contributor
        self.prefix = f"{contrib.FIT_PREFIX}{contributor}/"

    def _objects(self) -> list[dict]:
        return [o for o in self.bucket.objects(self.prefix) if contrib.parse_fit_key(o["key"])]

    def rides(self) -> list[StoredRide]:
        """Each ride's newest upload, newest ride first."""
        newest: dict[str, dict] = {}
        for item in self._objects():
            _, ride_id, _ = contrib.parse_fit_key(item["key"])
            if ride_id not in newest or item["last_modified"] > newest[ride_id]["last_modified"]:
                newest[ride_id] = item
        rides = [StoredRide(r, _parse_time(o["last_modified"]), int(o["size"])) for r, o in newest.items()]
        return sorted(rides, key=lambda ride: ride.ride_id, reverse=True)

    def uploads_since(self, since: datetime) -> int:
        return sum(1 for o in self._objects() if _parse_time(o["last_modified"]) > since)

    def store(self, ride: CheckedRide, now: datetime) -> bool:
        """Keep the ride; False if this exact file is already stored."""
        key = contrib.fit_key(self.contributor, ride.ride_id, ride.sha256)
        if self.bucket.exists(key):
            return False
        if self.uploads_since(now - timedelta(days=1)) >= DAILY_LIMIT:
            raise Rejected(f"you have uploaded {DAILY_LIMIT} files in the last 24 hours; try again tomorrow")
        self.bucket.put(key, ride.data, "application/vnd.ant.fit")
        return True

    def delete(self, ride_id: str) -> int:
        """Delete every upload of a ride; returns how many files went."""
        if not contrib.RIDE_ID_PATTERN.fullmatch(ride_id):
            raise Rejected("no such ride")
        keys = [o["key"] for o in self.bucket.objects(f"{self.prefix}{ride_id}/")]
        for key in keys:
            self.bucket.delete(key)
        return len(keys)


class LocalBucket:
    """A directory standing in for the bucket, for running the page locally (``--dev-bucket``)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.bucket = str(root)

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if self.root.resolve() not in path.parents:
            raise ValueError(f"key outside the bucket: {key}")
        return path

    def objects(self, prefix: str = "") -> list[dict]:
        found = []
        for path in sorted(self.root.rglob("*")) if self.root.exists() else []:
            key = path.relative_to(self.root).as_posix()
            if path.is_file() and key.startswith(prefix):
                stat = path.stat()
                found.append({"key": key, "size": stat.st_size, "etag": "",
                              "last_modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()})
        return found

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def put(self, key: str, data: bytes, content_type: str = "") -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)
