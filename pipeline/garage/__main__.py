"""Serve the garage page.

In the cluster (behind Cloudflare Access):
    CF_ACCESS_TEAM_DOMAIN=<team>.cloudflareaccess.com CF_ACCESS_AUD=<aud tag> \\
    GARAGE_ALLOWED_EMAILS=<email>[,<email>] PGHOST=... python -m pipeline.garage

Locally, against a test database, with no Access check (binds to 127.0.0.1 only):
    RANDOSENSE_DATABASE_URL=... python -m pipeline.garage --dev-no-auth
"""

from __future__ import annotations

import argparse
import logging
import os
from collections.abc import Iterable

import uvicorn

from pipeline.db import connect
from pipeline.garage.app import Settings, create_app
from pipeline.garage.auth import AccessConfig, AccessVerifier, parse_emails


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--dev-no-auth", action="store_true",
                        help="skip the Access check and listen on 127.0.0.1 only")
    args = parser.parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

    settings = Settings(
        base_path=os.environ.get("GARAGE_BASE_PATH", Settings.base_path),
        timezone=os.environ.get("GARAGE_TIMEZONE", Settings.timezone),
    )
    if args.dev_no_auth:
        verifier, host = None, "127.0.0.1"
    else:
        verifier = AccessVerifier(AccessConfig(
            team_domain=os.environ.get("CF_ACCESS_TEAM_DOMAIN", ""),
            audience=os.environ.get("CF_ACCESS_AUD", ""),
            allowed_emails=parse_emails(os.environ.get("GARAGE_ALLOWED_EMAILS")),
        ))
        host = args.host
    app = create_app(settings, verifier, connect, allow_no_auth=args.dev_no_auth)
    uvicorn.run(app, host=host, port=args.port, proxy_headers=False, access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
