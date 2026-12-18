#!/usr/bin/env python3
"""Check that the database backups are being pruned, not just written (randosense-db-backups).

Retention is enforced by the jobs that write the backups (deploy/README.md, "Database"): the
operator keeps point-in-time backups (barman/) for 30 days, and the nightly dump job deletes dumps
(pg_dump/) older than 60 days. This checks, from the bucket and the cluster's status:

- the latest base backup is recent (backups are still running),
- the oldest base backup and WAL are no older than the 30-day window plus the backup that starts it,
- the oldest dump is no older than 60 days plus a day,
- the cluster's first recoverability point is within that window.

Prints dates, counts and sizes only. Exit 0 if all pass, 1 otherwise. ``--notify`` also shows a
macOS notification; ``--once <plist>`` (launchd) removes that launch agent after running, so a
scheduled check runs a single time.

    python deploy/check_backups.py
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pipeline.r2 import Bucket  # noqa: E402

BUCKET = "randosense-db-backups"
R2_ENV = Path("~/.config/randosense/r2-db-backup.env")
BASE_RETENTION = timedelta(days=30)
DUMP_RETENTION = timedelta(days=60)
SLACK = timedelta(days=2)  # the backup that starts the window, and a late run
MAX_BACKUP_AGE = timedelta(hours=26)


def parse(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def check(now: datetime) -> tuple[bool, list[str]]:
    bucket = Bucket.from_environment(BUCKET, R2_ENV)
    groups: dict[str, list[dict]] = {"base": [], "wals": [], "dump": []}
    for item in bucket.objects():
        parts = item["key"].split("/")
        if parts[0] == "barman" and len(parts) > 2 and parts[2] in ("base", "wals"):
            groups[parts[2]].append(item)
        elif parts[0] == "pg_dump":
            groups["dump"].append(item)
    status = json.loads(subprocess.run(
        ["kubectl", "get", "cluster", "randosense-db", "-n", "default", "-o", "json"],
        check=True, capture_output=True, text=True).stdout)["status"]

    lines, ok = [], True

    def verdict(passed: bool, text: str) -> None:
        nonlocal ok
        ok &= passed
        lines.append(f"{'ok  ' if passed else 'FAIL'} {text}")

    for name, items in groups.items():
        if not items:
            verdict(False, f"{name}: no objects")
            continue
        oldest = min(parse(o["last_modified"]) for o in items)
        newest = max(parse(o["last_modified"]) for o in items)
        size = sum(o["size"] for o in items) / 1e6
        limit = (DUMP_RETENTION if name == "dump" else BASE_RETENTION) + SLACK
        verdict(now - oldest <= limit,
                f"{name}: {len(items)} objects, {size:.1f} MB, oldest {oldest:%Y-%m-%d} "
                f"({(now - oldest).days} days; limit {limit.days}), newest {newest:%Y-%m-%d %H:%M}Z")
    last = parse(status["lastSuccessfulBackup"])
    verdict(now - last <= MAX_BACKUP_AGE, f"last base backup {last:%Y-%m-%d %H:%M}Z")
    first = parse(status["firstRecoverabilityPoint"])
    verdict(now - first <= BASE_RETENTION + SLACK,
            f"first recoverability point {first:%Y-%m-%d} ({(now - first).days} days ago)")
    return ok, lines


def notify(title: str, message: str) -> None:
    script = f"display notification {json.dumps(message)} with title {json.dumps(title)}"
    subprocess.run(["osascript", "-e", script], check=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--notify", action="store_true", help="show a macOS notification with the result")
    parser.add_argument("--once", type=Path, metavar="PLIST", help="remove this launch agent after running")
    args = parser.parse_args()
    print(f"backup retention check, {datetime.now().astimezone():%Y-%m-%d %H:%M %Z}")
    try:
        ok, lines = check(datetime.now(timezone.utc))
        print("\n".join(lines))
        summary = "pruning works" if ok else "something is off: " + "; ".join(l[5:] for l in lines if l.startswith("FAIL"))
    except Exception as error:  # noqa: BLE001 - report any failure (off the LAN, expired token, ...)
        ok, summary = False, f"could not run the check ({type(error).__name__}); run it by hand"
        print(summary, file=sys.stderr)
    if args.notify:
        notify("randoSense backups", f"{summary}. Log: ~/Library/Logs/randosense-backup-check.log")
    if args.once:
        # One run, pass or fail: the notification says what to do. Unloading the agent ends this
        # process, so the plist goes first.
        label = args.once.stem
        sys.stdout.flush()
        sys.stderr.flush()
        args.once.unlink(missing_ok=True)
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"], check=False)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
