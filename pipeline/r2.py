"""A minimal client for one Cloudflare R2 bucket over its S3-compatible API (standard library only).

Bucket-scoped R2 tokens work only through the S3 API, not Cloudflare's REST API, so jobs that
should touch a single bucket use this. Requests are signed with AWS Signature Version 4.

Credentials come from the environment (``CLOUDFLARE_R2_ENDPOINT``, ``CLOUDFLARE_ACCESS_KEY_ID``,
``CLOUDFLARE_SECRET_ACCESS_KEY``) or, for whatever is not set there, from an env file such as
``~/.config/randosense/r2-bronze.env``. They are never printed.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

REGION = "auto"
SERVICE = "s3"
CREDENTIAL_KEYS = ("CLOUDFLARE_R2_ENDPOINT", "CLOUDFLARE_ACCESS_KEY_ID", "CLOUDFLARE_SECRET_ACCESS_KEY")
S3_NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"


class R2Error(RuntimeError):
    pass


def _quote(text: str) -> str:
    return urllib.parse.quote(text, safe="-_.~")


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def sign(
    method: str,
    url: str,
    headers: Mapping[str, str],
    payload_sha256: str,
    access_key: str,
    secret_key: str,
    now: datetime,
    region: str = REGION,
) -> dict[str, str]:
    """The request's headers plus ``x-amz-date``, ``x-amz-content-sha256`` and ``Authorization``.

    The URL's path must already be percent-encoded as it will be sent; query parameters are
    canonicalized here.
    """
    parts = urllib.parse.urlsplit(url)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date = amz_date[:8]
    signed = {k.lower(): str(v).strip() for k, v in headers.items()}
    signed["host"] = parts.netloc
    signed["x-amz-date"] = amz_date
    signed["x-amz-content-sha256"] = payload_sha256
    names = sorted(signed)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    canonical_query = "&".join(f"{_quote(k)}={_quote(v)}" for k, v in sorted(query))
    canonical_request = "\n".join(
        [
            method,
            parts.path or "/",
            canonical_query,
            "".join(f"{name}:{signed[name]}\n" for name in names),
            ";".join(names),
            payload_sha256,
        ]
    )
    scope = f"{date}/{region}/{SERVICE}/aws4_request"
    string_to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical_request.encode()).hexdigest()]
    )
    key = _hmac(_hmac(_hmac(_hmac(f"AWS4{secret_key}".encode(), date), region), SERVICE), "aws4_request")
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    out = {k: v for k, v in headers.items()}
    out["x-amz-date"] = amz_date
    out["x-amz-content-sha256"] = payload_sha256
    out["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={';'.join(names)}, Signature={signature}"
    )
    return out


def read_env_file(path: Path) -> dict[str, str]:
    values = {}
    for line in path.expanduser().read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("'\"")
    return values


@dataclass
class Bucket:
    endpoint: str  # https://<account id>.r2.cloudflarestorage.com
    bucket: str
    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    timeout: float = 60.0

    @classmethod
    def from_environment(cls, bucket: str, env_file: Path | None = None) -> "Bucket":
        values = {k: os.environ[k] for k in CREDENTIAL_KEYS if os.environ.get(k)}
        if len(values) < len(CREDENTIAL_KEYS) and env_file is not None and env_file.expanduser().exists():
            values = {**read_env_file(env_file), **values}
        missing = [k for k in CREDENTIAL_KEYS if not values.get(k)]
        if missing:
            raise R2Error(f"missing R2 credentials: {', '.join(missing)}")
        return cls(values["CLOUDFLARE_R2_ENDPOINT"].rstrip("/"), bucket,
                   values["CLOUDFLARE_ACCESS_KEY_ID"], values["CLOUDFLARE_SECRET_ACCESS_KEY"])

    def _request(self, method: str, key: str = "", query: Mapping[str, str] | None = None,
                 data: bytes = b"", headers: Mapping[str, str] | None = None) -> tuple[int, bytes]:
        path = f"/{_quote(self.bucket)}" + (f"/{urllib.parse.quote(key, safe='/-_.~')}" if key else "")
        url = self.endpoint + path
        if query:
            # Sent exactly as signed (S3 wants "/" in values encoded too).
            url += "?" + "&".join(f"{_quote(k)}={_quote(v)}" for k, v in sorted(query.items()))
        signed = sign(method, url, headers or {}, hashlib.sha256(data).hexdigest(),
                      self.access_key, self.secret_key, datetime.now(timezone.utc))
        request = urllib.request.Request(url, data=data if method == "PUT" else None,
                                         headers=signed, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            body = error.read()
            if error.code == 404:
                return 404, body
            code = ET.fromstring(body).findtext("Code") if body.startswith(b"<") else ""
            raise R2Error(f"R2 {method} {key or self.bucket} failed: HTTP {error.code} {code}") from None

    def exists(self, key: str) -> bool:
        return self._request("HEAD", key)[0] == 200

    def get(self, key: str) -> bytes | None:
        status, body = self._request("GET", key)
        return body if status == 200 else None

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self._request("PUT", key, data=data, headers={"Content-Type": content_type})

    def list(self, prefix: str = "") -> list[str]:
        return [o["key"] for o in self.objects(prefix)]

    def objects(self, prefix: str = "") -> list[dict[str, str | int]]:
        """Every object under the prefix: key, size, and last_modified (ISO 8601, UTC)."""
        found: list[dict[str, str | int]] = []
        token = None
        while True:
            query = {"list-type": "2", "prefix": prefix}
            if token:
                query["continuation-token"] = token
            status, body = self._request("GET", query=query)
            if status != 200:
                raise R2Error(f"R2 list {prefix!r} failed: HTTP {status}")
            root = ET.fromstring(body)
            found += [
                {"key": c.findtext(f"{S3_NS}Key"), "size": int(c.findtext(f"{S3_NS}Size") or 0),
                 "last_modified": c.findtext(f"{S3_NS}LastModified") or ""}
                for c in root.findall(f"{S3_NS}Contents")
            ]
            if root.findtext(f"{S3_NS}IsTruncated") != "true":
                return found
            token = root.findtext(f"{S3_NS}NextContinuationToken")
