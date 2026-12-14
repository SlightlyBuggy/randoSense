#!/usr/bin/env python3
"""Apply the numbered SQL migrations in ``pipeline/db/migrations`` to the randoSense database.

Each file runs in its own transaction and is recorded in ``public.schema_migrations`` with its
SHA-256. An applied migration is never edited: if a file's checksum no longer matches, this
refuses to run, and the change belongs in a new migration. Run it as the database's app user
(the owner of everything in it), so the nightly ``pg_dump`` can read every object.

Connection: ``--url``, ``$RANDOSENSE_DATABASE_URL``, or the standard ``PG*`` variables.
"""

from __future__ import annotations

import argparse
import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import psycopg

from pipeline.db import connect

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
NAME_PATTERN = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
# Serializes concurrent runs (any constant shared by all runners).
LOCK_KEY = 0x72616E646F  # "rando"


@dataclass(frozen=True)
class Migration:
    version: str
    path: Path
    sha256: str

    @property
    def sql(self) -> str:
        return self.path.read_text(encoding="utf-8")


def find_migrations(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    migrations = []
    for path in sorted(directory.glob("*.sql")):
        match = NAME_PATTERN.match(path.name)
        if not match:
            raise ValueError(f"{path.name}: migration files are named NNNN_lowercase_words.sql")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        migrations.append(Migration(path.stem, path, digest))
    numbers = [m.version[:4] for m in migrations]
    if len(set(numbers)) != len(numbers):
        raise ValueError("two migrations share a number")
    return migrations


def applied_migrations(conn: psycopg.Connection) -> dict[str, str]:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS public.schema_migrations ("
        " version text PRIMARY KEY, sha256 text NOT NULL,"
        " applied_at timestamptz NOT NULL DEFAULT now())"
    )
    return dict(conn.execute("SELECT version, sha256 FROM public.schema_migrations").fetchall())


def migrate(conn: psycopg.Connection, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply pending migrations; return the versions applied."""
    migrations = find_migrations(directory)
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
        applied = applied_migrations(conn)
    for migration in migrations:
        recorded = applied.get(migration.version)
        if recorded is not None and recorded != migration.sha256:
            raise ValueError(
                f"{migration.path.name} changed after it was applied; "
                "put the change in a new migration instead"
            )
    unknown = sorted(set(applied) - {m.version for m in migrations})
    if unknown:
        raise ValueError(f"the database has migrations this checkout lacks: {', '.join(unknown)}")

    done = []
    for migration in migrations:
        if migration.version in applied:
            continue
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
            # Another runner may have applied it while this one waited for the lock.
            if conn.execute(
                "SELECT 1 FROM public.schema_migrations WHERE version = %s", (migration.version,)
            ).fetchone():
                continue
            conn.execute(migration.sql)
            conn.execute(
                "INSERT INTO public.schema_migrations (version, sha256) VALUES (%s, %s)",
                (migration.version, migration.sha256),
            )
        done.append(migration.version)
    return done


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", help="database URL (default: $RANDOSENSE_DATABASE_URL or PG* variables)")
    parser.add_argument("--status", action="store_true", help="list migrations and whether each is applied")
    args = parser.parse_args(argv)
    try:
        with connect(args.url) as conn:
            conn.autocommit = True
            if args.status:
                with conn.transaction():
                    applied = applied_migrations(conn)
                for migration in find_migrations():
                    state = "applied" if migration.version in applied else "pending"
                    print(f"{migration.version}: {state}")
                return 0
            done = migrate(conn)
    except (psycopg.Error, ValueError) as error:
        parser.error(str(error).strip())
    print(f"applied {', '.join(done)}" if done else "database is up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
