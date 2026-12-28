#!/usr/bin/env python3
"""Copy cycling activities from Garmin Connect into the bronze bucket, unchanged.

Bronze is the private R2 bucket ``randosense-bronze``. Each activity's original FIT file is
stored once, exactly as Garmin serves it, under ``fit/<activity id>/<sha256>.fit``; an R2 bucket
lock makes everything under ``fit/`` permanent (no overwrite, no delete, whoever holds the key).
Next to it, ``activities/<activity id>.json`` keeps Garmin's activity summary and gear, which are
metadata and may be rewritten, and ``weather/<activity id>.json`` Garmin's weather report for the
activity (fetched once per activity, so rides stored before weather was kept are filled in; a
failed request is retried on the next run). Only cycling activities from ``SINCE`` on are copied: earlier rides
are bench tests and synthetic data, not measurements. The gear says which bike a ride was on
(``pipeline.ride_setup``) and is often corrected in Garmin Connect after the ride has synced, so it
is fetched again for rides from the last ``GEAR_RECHECK_DAYS`` days and the description rewritten
when it changed.

An activity already in bronze is not downloaded again; ``--recheck`` downloads every one and
stores a new file if Garmin's copy changed (the old one stays).

Garmin Connect has no official API for individuals; this uses the unofficial ``garminconnect``
library, which signs in as the user. Sign in once on a computer with ``login`` (password and, if
enabled, the two-factor code are asked for and never stored); that writes a session token. The
token's refresh token rotates, so every run saves the token it ends with: to a file locally, or,
in the cluster, back into the Kubernetes Secret it came from (the job may read and update that one
Secret and nothing else). Tokens are never printed.

    python -m pipeline.garmin_sync login
    python -m pipeline.garmin_sync sync                     # local token, ~/.config/randosense/r2-bronze.env
    python -m pipeline.garmin_sync sync --kube-secret randosense-garmin   # in the cluster
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import io
import json
import os
import ssl
import sys
import urllib.request
import zipfile
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from pipeline.bronze import (DEFAULT_BUCKET, DEFAULT_R2_ENV, ACTIVITY_PREFIX, FIT_PREFIX, WEATHER_PREFIX, activity_key,
                             fit_key, parse_fit_key, weather_key)
from pipeline.r2 import Bucket

# The first ride with the sensor mounted (the setup history starts the same day).
SINCE = date(2026, 12, 10)
GEAR_RECHECK_DAYS = 14
ACTIVITY_TYPE = "cycling"  # Garmin's parent type: road, gravel, mountain, indoor, ...
DEFAULT_TOKENS = Path("~/.config/randosense/garmin")
TOKEN_FILE = "garmin_tokens.json"


def extract_fit(download: bytes) -> bytes:
    """The FIT file from Garmin's "original" download: a zip holding one .fit, or the bare file."""
    if download[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(download)) as archive:
            names = [n for n in archive.namelist() if n.lower().endswith(".fit")]
            if len(names) != 1:
                raise ValueError(f"expected one .fit in the download, found {names or 'none'}")
            data = archive.read(names[0])
    else:
        data = download
    if len(data) < 12 or data[8:12] != b".FIT":
        raise ValueError("the download is not a FIT file")
    return data


# --- the sync -----------------------------------------------------------------------------------


class GarminLike(Protocol):
    def get_activities_by_date(self, startdate: str, enddate: str | None = None,
                               activitytype: str | None = None, sortorder: str | None = None) -> list[dict]: ...
    def download_activity(self, activity_id: str, dl_fmt: Any = ...) -> bytes: ...
    def get_activity_gear(self, activity_id: int | str) -> Any: ...
    def get_activity_weather(self, activity_id: str) -> Any: ...


class BucketLike(Protocol):
    def list(self, prefix: str = "") -> list[str]: ...
    def put(self, key: str, data: bytes, content_type: str = ...) -> None: ...
    def get(self, key: str) -> bytes | None: ...


def sync(
    garmin: GarminLike,
    bucket: BucketLike,
    download_original: Callable[[str], bytes],
    since: date = SINCE,
    today: date | None = None,
    recheck: bool = False,
    log: Callable[[str], None] = print,
) -> dict[str, int]:
    """Copy new (or, with ``recheck``, changed) cycling activities into bronze."""
    today = today or datetime.now(timezone.utc).date()
    activities = garmin.get_activities_by_date(since.isoformat(), today.isoformat(), ACTIVITY_TYPE, "asc")
    stored_fit: dict[str, set[str]] = {}
    for key in bucket.list(FIT_PREFIX):
        activity_id, _ = parse_fit_key(key)
        stored_fit.setdefault(activity_id, set()).add(key)
    described = {key[len(ACTIVITY_PREFIX):-len(".json")] for key in bucket.list(ACTIVITY_PREFIX)}
    weathered = {key[len(WEATHER_PREFIX):-len(".json")] for key in bucket.list(WEATHER_PREFIX)}
    counts = {"activities": len(activities), "stored": 0, "changed": 0, "unchanged": 0, "described": 0,
              "weather": 0, "regeared": 0}
    gear_from = (today - timedelta(days=GEAR_RECHECK_DAYS)).isoformat()
    for summary in activities:
        activity_id = str(summary["activityId"])
        if activity_id not in weathered:
            try:
                weather = garmin.get_activity_weather(activity_id)
            except Exception as error:  # noqa: BLE001 - weather is optional; retried next run
                log(f"no weather for {activity_id} yet ({type(error).__name__})")
            else:
                bucket.put(weather_key(activity_id), json.dumps(weather, indent=1).encode(), "application/json")
                counts["weather"] += 1
        have = stored_fit.get(activity_id, set())
        if have and not recheck and activity_id in described:
            counts["unchanged"] += 1
            if str(summary.get("startTimeLocal", ""))[:10] >= gear_from:
                counts["regeared"] += recheck_gear(garmin, bucket, activity_id, summary, log)
            continue
        if not have or recheck:
            data = extract_fit(download_original(activity_id))
            key = fit_key(activity_id, hashlib.sha256(data).hexdigest())
            if key in have:
                counts["unchanged"] += 1
            else:
                bucket.put(key, data, "application/vnd.ant.fit")
                counts["changed" if have else "stored"] += 1
                log(f"{'changed' if have else 'stored'} {activity_id} "
                    f"({summary.get('startTimeLocal', '?')}, "
                    f"{(summary.get('activityType') or {}).get('typeKey', '?')}, {len(data):,} bytes)")
                have = have | {key}
                stored_fit[activity_id] = have
                described.discard(activity_id)  # rewrite the description with the new file
        if activity_id not in described:
            record = {
                "activity_id": activity_id,
                "fit": sorted(have),
                "summary": summary,
                "gear": garmin.get_activity_gear(activity_id),
                "synced_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            bucket.put(activity_key(activity_id), json.dumps(record, indent=1).encode(), "application/json")
            counts["described"] += 1
    return counts


def recheck_gear(garmin: GarminLike, bucket: BucketLike, activity_id: str, summary: dict,
                 log: Callable[[str], None]) -> int:
    """Rewrite an activity's description if its gear changed in Garmin Connect; 1 if it did."""
    stored = bucket.get(activity_key(activity_id))
    record = json.loads(stored) if stored is not None else None
    gear = garmin.get_activity_gear(activity_id)
    if record is None or record.get("gear") == gear:
        return 0
    record.update(summary=summary, gear=gear, synced_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    bucket.put(activity_key(activity_id), json.dumps(record, indent=1).encode(), "application/json")
    log(f"gear changed for {activity_id}")
    return 1


# --- session tokens -----------------------------------------------------------------------------


class FileTokens:
    """The token in a local directory, readable only by the user."""

    def __init__(self, directory: Path) -> None:
        self.path = directory.expanduser() / TOKEN_FILE

    def load(self) -> str:
        if not self.path.exists():
            raise SystemExit(f"no Garmin session at {self.path}; run: python -m pipeline.garmin_sync login")
        return self.path.read_text(encoding="utf-8")

    def save(self, text: str) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.touch(mode=0o600)
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(self.path)


class KubeSecretTokens:
    """The token in a Kubernetes Secret, read and updated through the API with the pod's own
    service account (whose Role allows get and patch on this one Secret)."""

    ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")

    def __init__(self, name: str, key: str = TOKEN_FILE) -> None:
        self.name, self.key = name, key
        self.namespace = (self.ACCOUNT / "namespace").read_text().strip()
        host = os.environ["KUBERNETES_SERVICE_HOST"]
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        self.url = f"https://{host}:{port}/api/v1/namespaces/{self.namespace}/secrets/{name}"
        self.context = ssl.create_default_context(cafile=str(self.ACCOUNT / "ca.crt"))

    def _call(self, method: str, body: bytes | None = None) -> dict:
        headers = {"Authorization": f"Bearer {(self.ACCOUNT / 'token').read_text().strip()}",
                   "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/merge-patch+json"
        request = urllib.request.Request(self.url, data=body, headers=headers, method=method)
        with urllib.request.urlopen(request, context=self.context, timeout=30) as response:
            return json.load(response)

    def load(self) -> str:
        return base64.b64decode(self._call("GET")["data"][self.key]).decode()

    def save(self, text: str) -> None:
        patch = {"data": {self.key: base64.b64encode(text.encode()).decode()}}
        self._call("PATCH", json.dumps(patch).encode())


def signed_in(tokens: FileTokens | KubeSecretTokens):
    """A Garmin client from the stored session, and the session text it started with."""
    from garminconnect import Garmin

    text = tokens.load()
    garmin = Garmin()
    garmin.login(tokenstore=text)
    return garmin, text


def login(directory: Path) -> None:
    from garminconnect import Garmin

    email = input("Garmin Connect email: ").strip()
    password = getpass.getpass("Password (not stored): ")
    garmin = Garmin(email, password, prompt_mfa=lambda: input("Two-factor code: ").strip())
    garmin.login()
    FileTokens(directory).save(garmin.client.dumps())
    print(f"signed in; session saved to {directory.expanduser() / TOKEN_FILE} (readable only by you)")


# --- command line -------------------------------------------------------------------------------


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    sign_in = commands.add_parser("login", help="sign in once and save the session token")
    sign_in.add_argument("--tokens", type=Path, default=DEFAULT_TOKENS)
    run = commands.add_parser("sync", help="copy new cycling activities into bronze")
    where = run.add_mutually_exclusive_group()
    where.add_argument("--tokens", type=Path, default=DEFAULT_TOKENS, help="local session directory")
    where.add_argument("--kube-secret", help="Kubernetes Secret holding the session (in the cluster)")
    run.add_argument("--bucket", default=DEFAULT_BUCKET)
    run.add_argument("--r2-env", type=Path, default=DEFAULT_R2_ENV,
                     help="env file with the bucket's credentials, used for any not in the environment")
    run.add_argument("--since", type=date.fromisoformat, default=SINCE)
    run.add_argument("--recheck", action="store_true", help="download every activity and compare")
    args = parser.parse_args(argv)

    if args.command == "login":
        login(args.tokens)
        return 0

    from garminconnect import Garmin

    tokens = KubeSecretTokens(args.kube_secret) if args.kube_secret else FileTokens(args.tokens)
    bucket = Bucket.from_environment(args.bucket, args.r2_env)
    garmin, started_with = signed_in(tokens)
    try:
        counts = sync(
            garmin, bucket,
            lambda activity_id: garmin.download_activity(activity_id, Garmin.ActivityDownloadFormat.ORIGINAL),
            since=args.since, recheck=args.recheck,
        )
    finally:
        # The refresh token rotates: keep whatever the session ended with, even after a failure.
        ended_with = garmin.client.dumps()
        if ended_with != started_with:
            tokens.save(ended_with)
            print("session token refreshed and saved")
    print(
        f"{counts['activities']} cycling activities since {args.since}: {counts['stored']} new, "
        f"{counts['changed']} changed, {counts['unchanged']} already in {args.bucket}"
        + (f"; {counts['weather']} weather report(s) stored" if counts["weather"] else "")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
