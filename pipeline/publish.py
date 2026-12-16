#!/usr/bin/env python3
"""Upload the public roughness map to the Cloudflare R2 bucket the site is served from.

The bucket is private; the cluster's ``randosense-map`` deployment pulls it and serves it at
hunterandmarykate.org/randosense/ (see ``deploy/helm/randosense-map``). Only a page built with
``pipeline.heatmap --public`` (or the model page, ``pipeline.model_page``) is accepted: this
refuses any page whose embedded data is not marked public, so the private map (timestamps, speeds, the home area) cannot be uploaded by
mistake.

Photos for the project page (JPEG) go in the same directory and are published through here too,
never uploaded to the bucket by hand: phone photos carry the GPS position they were taken at, so
every JPEG is stripped of its metadata (EXIF, XMP, comments, appended preview images) on the way
up, and refused if anything resembling metadata survives.

Uploads go through R2's S3 API with a token limited to that one bucket (``pipeline.r2``:
``R2_RANDOSENSE_WEB_*`` or the generic variables, else ``~/.config/randosense/r2-web.env``), so
the cluster's map job can publish without an account-wide key. Files whose content is already in
the bucket are not uploaded again. Credentials are never printed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from pipeline.r2 import Bucket, R2Error

DEFAULT_BUCKET = "randosense-web"
DEFAULT_SOURCE = Path("pipeline/output/public")
DEFAULT_R2_ENV = Path("~/.config/randosense/r2-web.env")
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".json": "application/json",
    ".jpg": "image/jpeg",
}
# Byte strings that mark photo metadata; none may remain in a published JPEG.
METADATA_MARKERS = (b"Exif\x00", b"http://ns.adobe.com/xap/", b"GPS", b"MPF\x00")


def strip_jpeg_metadata(data: bytes) -> bytes:
    """The JPEG with every APPn segment except its ICC colour profile, every comment, and
    anything after the image (iPhones append preview images, each with its own metadata) removed."""
    if data[:2] != b"\xff\xd8":
        raise ValueError("not a JPEG")
    out = bytearray(data[:2])
    i = 2
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            raise ValueError("malformed JPEG")
        marker = data[i + 1]
        if marker == 0xDA:  # start of scan: entropy-coded data through the end of the image
            end = data.find(b"\xff\xd9", i)
            if end < 0:
                raise ValueError("truncated JPEG")
            out += data[i : end + 2]
            break
        length = int.from_bytes(data[i + 2 : i + 4], "big")
        segment = data[i : i + 2 + length]
        icc = marker == 0xE2 and segment[4:16] == b"ICC_PROFILE\x00"
        if not (0xE1 <= marker <= 0xEF or marker == 0xFE) or icc:
            out += segment
        i += 2 + length
    else:
        raise ValueError("JPEG has no image data")
    return bytes(out)


def publishable_bytes(path: Path) -> bytes:
    data = path.read_bytes()
    if path.suffix != ".jpg":
        return data
    clean = strip_jpeg_metadata(data)
    # The image data itself can contain any bytes; check only the headers before it.
    headers = clean[: clean.find(b"\xff\xda")]
    found = [m for m in METADATA_MARKERS if m in headers]
    if found:
        raise ValueError(f"{path}: metadata left after stripping ({found}); not publishing it")
    return clean


def check_public_page(path: Path) -> None:
    """Refuse a page that was not built with --public."""
    match = re.search(r"const DATA = (.*);\n", path.read_text(encoding="utf-8"))
    if not match:
        raise ValueError(f"{path} is not a roughness map page")
    data = json.loads(match.group(1))
    if data.get("public") is not True or data.get("impacts"):
        raise ValueError(f"{path} is not a public page; build it with pipeline.heatmap --public")


def files_to_publish(source: Path) -> list[Path]:
    index = source / "index.html"
    if not index.exists():
        raise ValueError(f"{index} not found; build it with pipeline.heatmap --public")
    files = sorted(p for p in source.rglob("*") if p.is_file() and not p.name.startswith("."))
    for path in files:
        if path.suffix not in CONTENT_TYPES:
            raise ValueError(f"{path}: unexpected file type; only {sorted(CONTENT_TYPES)} are published")
        if path.suffix == ".html":
            check_public_page(path)
        if path.suffix == ".jpg":
            publishable_bytes(path)
    return files


def publish(bucket: Any, source: Path, log: Callable[[str], None] = print, dry_run: bool = False) -> int:
    """Check every file, then upload those whose content differs from the bucket's. Returns the
    number uploaded (with dry_run, the number that would be)."""
    files = files_to_publish(source)
    remote = {o["key"]: o["etag"] for o in bucket.objects("")}
    uploaded = 0
    for path in files:
        key = path.relative_to(source).as_posix()
        data = publishable_bytes(path)
        if remote.get(key) == hashlib.md5(data).hexdigest():  # noqa: S324 - R2's ETag
            continue
        uploaded += 1
        if dry_run:
            log(f"would upload {key} ({len(data):,} bytes)")
            continue
        bucket.put(key, data, CONTENT_TYPES[path.suffix])
        stripped = " (metadata stripped)" if path.suffix == ".jpg" else ""
        log(f"uploaded {key} ({len(data):,} bytes){stripped} to r2://{bucket.bucket}/{key}")
    return uploaded


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("source", type=Path, nargs="?", default=DEFAULT_SOURCE, help="public page directory")
    parser.add_argument("--bucket", default=DEFAULT_BUCKET)
    parser.add_argument("--r2-env", type=Path, default=DEFAULT_R2_ENV,
                        help="env file with the bucket's credentials, used for any not in the environment")
    parser.add_argument("--dry-run", action="store_true", help="check the files and list what would change, without uploading")
    args = parser.parse_args(argv)
    try:
        count = publish(Bucket.from_environment(args.bucket, args.r2_env), args.source, dry_run=args.dry_run)
        if not count:
            print(f"{args.bucket} already up to date")
        elif not args.dry_run:
            print(f"{count} file(s) uploaded to {args.bucket}")
    except (OSError, ValueError, R2Error) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
