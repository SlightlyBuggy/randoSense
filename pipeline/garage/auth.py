"""Cloudflare Access check for the garage page.

Access sits in front of the page, but the cluster's ingress is also reachable straight from the
internet (the router forwards 80/443), which skips Access. So the app checks the token Access
adds to every request it lets through (``Cf-Access-Jwt-Assertion``): signed by the team's keys,
for this application's audience tag, not expired, and for an allowed email.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import jwt

HEADER = "Cf-Access-Jwt-Assertion"


class AccessDenied(Exception):
    """The request did not come through Access for an allowed user."""


@dataclass(frozen=True)
class AccessConfig:
    team_domain: str  # <team>.cloudflareaccess.com
    audience: str  # the Access application's AUD tag
    allowed_emails: frozenset[str]

    @property
    def issuer(self) -> str:
        return f"https://{self.team_domain}"

    @property
    def certs_url(self) -> str:
        return f"{self.issuer}/cdn-cgi/access/certs"


def parse_emails(text: str | None) -> frozenset[str]:
    return frozenset(e.strip().lower() for e in (text or "").split(",") if e.strip())


class AccessVerifier:
    """Checks Access tokens. ``signing_key`` maps a token to its public key (tests pass their own;
    the default fetches and caches the team's published keys)."""

    def __init__(self, config: AccessConfig, signing_key: Callable[[str], Any] | None = None) -> None:
        if not config.team_domain or not config.audience or not config.allowed_emails:
            raise ValueError("Access needs a team domain, an audience tag and at least one allowed email")
        self.config = config
        if signing_key is None:
            client = jwt.PyJWKClient(config.certs_url, cache_keys=True, lifespan=3600)
            signing_key = lambda token: client.get_signing_key_from_jwt(token).key  # noqa: E731
        self._signing_key = signing_key

    def verify(self, token: str | None) -> str:
        """The allowed user's email, or AccessDenied."""
        if not token:
            raise AccessDenied("no Access token")
        try:
            claims = jwt.decode(
                token,
                self._signing_key(token),
                algorithms=["RS256"],
                audience=self.config.audience,
                issuer=self.config.issuer,
                options={"require": ["exp", "iat", "aud", "iss"]},
                leeway=30,
            )
        except jwt.PyJWTError as exc:
            raise AccessDenied(f"invalid Access token: {exc}") from exc
        email = str(claims.get("email", "")).lower()
        if email not in self.config.allowed_emails:
            raise AccessDenied("user not allowed")
        return email


def same_origin(origin: str | None, host: str | None) -> bool:
    """Whether a form post came from this site: its Origin's host is the request's Host."""
    if not origin or not host or origin == "null":
        return False
    netloc = origin.split("://", 1)[-1].rstrip("/")
    return netloc == host
