"""Database access for randoSense: schema migrations and setup tracking."""

from __future__ import annotations

import os

import psycopg

DATABASE_URL_ENV = "RANDOSENSE_DATABASE_URL"


def connect(url: str | None = None) -> psycopg.Connection:
    """Connect with an explicit URL, $RANDOSENSE_DATABASE_URL, or the standard PG* variables."""
    return psycopg.connect(url if url is not None else os.environ.get(DATABASE_URL_ENV, ""))
