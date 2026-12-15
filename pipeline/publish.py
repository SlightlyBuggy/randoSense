#!/usr/bin/env python3
"""Upload the public roughness map to the Cloudflare R2 bucket the site is served from.

The bucket is private; the cluster's ``randosense-map`` deployment pulls it and serves it at
hunterandmarykate.org/randosense/ (see ``deploy/helm/randosense-map``). Only a page built with
``pipeline.heatmap --public`` is accepted: this refuses any page whose embedded data is not
marked public, so the private map (timestamps, speeds, the home area) cannot be uploaded by
mistake.

Photos for the project page (JPEG) go in the same directory and are published through here too,
never uploaded to the bucket by hand: phone photos carry the GPS position they were taken at, so
every JPEG is stripped of its metadata (EXIF, XMP, comments, appended preview images) on the way
up, and refused if anything resembling metadata survives.

Credentials come from the environment (``CLOUDFLARE_ACCOUNT_ID``, ``CLOUDFLARE_API_TOKEN``),
or from ``~/.config/randosense/cloudflare.env`` when they are not set. They are never printed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from pathlib import Path

DEFAULT_BUCKET = "randosense-web"
DEFAULT_SOURCE = Path("pipeline/output/public")
DEFAULT_CREDENTIALS = Path("~/.config/randosense/cloudflare.env")
API = "https://api.cloudflare.com/client/v4/accounts/{account}/r2/buckets/{bucket}/objects/{key}"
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


def load_credentials(path: Path) -> tuple[str, str]:
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
    token = os.environ.get("CLOUDFLARE_API_TOKEN")
    if not (account and token) and path.expanduser().exists():
        for line in path.expanduser().read_text(encoding="utf-8").splitlines():
            name, _, value = line.strip().partition("=")
            value = value.strip().strip("'\"")
            if name == "CLOUDFLARE_ACCOUNT_ID" and not account:
                account = value
            elif name == "CLOUDFLARE_API_TOKEN" and not token:
                token = value
    if not (account and token):
        raise ValueError(f"set CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN, or put them in {path}")
    return account, token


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


def upload(account: str, token: str, bucket: str, key: str, path: Path, data: bytes) -> None:
    url = API.format(account=account, bucket=bucket, key=urllib.parse.quote(key))
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Authorization": f"Bearer {token}", "Content-Type": CONTENT_TYPES[path.suffix]},
        method="PUT",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = json.load(response)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"upload of {key} failed: HTTP {error.code} {error.read()[:300]!r}") from None
    if not body.get("success"):
        raise RuntimeError(f"upload of {key} failed: {body.get('errors')}")


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("source", type=Path, nargs="?", default=DEFAULT_SOURCE, help="public page directory")
    parser.add_argument("--bucket", default=DEFAULT_BUCKET)
    parser.add_argument("--credentials", type=Path, default=DEFAULT_CREDENTIALS)
    parser.add_argument("--dry-run", action="store_true", help="check the files without uploading")
    args = parser.parse_args(argv)
    try:
        files = files_to_publish(args.source)
        if args.dry_run:
            for path in files:
                print(f"would upload {path.relative_to(args.source).as_posix()}")
            return 0
        account, token = load_credentials(args.credentials)
        for path in files:
            key = path.relative_to(args.source).as_posix()
            data = publishable_bytes(path)
            upload(account, token, args.bucket, key, path, data)
            stripped = " (metadata stripped)" if path.suffix == ".jpg" else ""
            print(f"uploaded {key} ({len(data):,} bytes){stripped} to r2://{args.bucket}/{key}")
    except (OSError, ValueError, RuntimeError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
