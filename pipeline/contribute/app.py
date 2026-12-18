"""The contributor page: upload rides, see and delete your own.

Plain HTML forms; no JavaScript. Behind its own Cloudflare Access application, and the app
verifies the Access token itself (``pipeline.access``). Who may use it is ``setup.contributors``:
a verified email with no contributor row gets a "not set up yet" page. The contributor's ID, never
their email, is what reaches storage and logs.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import psycopg
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from pipeline.access import HEADER, AccessDenied, AccessVerifier, same_origin
from pipeline.contribute import uploads

log = logging.getLogger("contribute")

TEMPLATE_DIR = Path(__file__).with_name("templates")
# One form post: Cloudflare's own request limit on its free plan. Files are checked one at a time,
# so at most one (up to MAX_FILE_BYTES) is held in memory.
MAX_REQUEST_BYTES = 100 * 1024 * 1024
READ_CHUNK = 1 << 20


@dataclass(frozen=True)
class Settings:
    base_path: str = "/randosense/contribute"
    timezone: str = "America/Chicago"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def contributor_for(connect: Callable[[], psycopg.Connection], email: str) -> int | None:
    with connect() as conn:
        row = conn.execute("SELECT setup.contributor_for_email(%s)", (email,)).fetchone()
    return None if row is None or row[0] is None else int(row[0])


def create_app(
    settings: Settings,
    verifier: AccessVerifier | None,
    connect: Callable[[], psycopg.Connection],
    bucket: Any,
    *,
    dev_contributor: int | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> FastAPI:
    """``verifier`` None is refused unless ``dev_contributor`` names who to act as (local only)."""
    if verifier is None and dev_contributor is None:
        raise ValueError("refusing to serve the contributor page without Access verification")
    base = settings.base_path.rstrip("/")
    zone = ZoneInfo(settings.timezone)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    router = APIRouter(prefix=base)
    templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
    templates.env.filters["local"] = lambda at: at.astimezone(zone).strftime("%b %-d, %Y %-I:%M %p")
    templates.env.filters["megabytes"] = lambda size: f"{size / (1024 * 1024):.1f} MB"

    def headers(response: Response) -> Response:
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"
        )
        return response

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> PlainTextResponse:
        return PlainTextResponse("ok")

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.url.path == "/healthz":
            return await call_next(request)
        if verifier is None:
            contributor: int | None = dev_contributor
        else:
            try:
                # May fetch Access's signing keys, and asks the database: off the event loop.
                email = await run_in_threadpool(verifier.verify, request.headers.get(HEADER))
                contributor = await run_in_threadpool(contributor_for, connect, email)
            except AccessDenied as exc:
                log.warning("denied %s %s: %s", request.method, request.url.path, exc)
                return PlainTextResponse("Forbidden", status_code=403)
        if contributor is None:
            log.info("signed in without a contributor row")
            return headers(templates.TemplateResponse(request, "not_set_up.html", {}, status_code=403))
        if request.method not in ("GET", "HEAD") and not same_origin(
            request.headers.get("origin"), request.headers.get("host")
        ):
            return PlainTextResponse("Forbidden: cross-site form post", status_code=403)
        request.state.contributor = contributor
        return headers(await call_next(request))

    def page(request: Request, *, results: list[tuple[str, str]] | None = None, error: str | None = None,
             status: int = 200) -> Response:
        contributor = request.state.contributor
        try:
            store = uploads.RideStore(bucket, contributor)
            rides = store.rides()
        except uploads.Rejected as exc:
            store, rides, error = None, [], str(exc)
        return templates.TemplateResponse(request, "index.html", {
            "base": base, "rides": rides, "results": results or [], "error": error,
            "can_upload": store is not None, "done": request.query_params.get("done"),
            "max_mb": uploads.MAX_FILE_BYTES // (1024 * 1024), "max_files": uploads.MAX_FILES_PER_UPLOAD,
        }, status_code=status)

    @router.get("/")
    def index(request: Request) -> Response:
        return page(request)

    @router.post("/upload")
    async def upload(request: Request) -> Response:
        declared = request.headers.get("content-length")
        if declared is None or not declared.isdigit() or int(declared) > MAX_REQUEST_BYTES:
            return await run_in_threadpool(page, request, error="That upload is too large.", status=413)
        form = await request.form(max_files=uploads.MAX_FILES_PER_UPLOAD, max_fields=5)
        files = [f for f in form.getlist("fit") if isinstance(f, UploadFile) and f.filename]
        if not files:
            return await run_in_threadpool(page, request, error="Choose a FIT file to upload.", status=400)
        try:
            store = uploads.RideStore(bucket, request.state.contributor)
        except uploads.Rejected as exc:
            return await run_in_threadpool(page, request, error=str(exc), status=400)
        results: list[tuple[str, str]] = []
        for item in files:
            data = bytearray()
            while chunk := await item.read(READ_CHUNK):
                data += chunk
                if len(data) > uploads.MAX_FILE_BYTES:
                    break
            content = None if len(data) > uploads.MAX_FILE_BYTES else bytes(data)
            del data
            await item.close()
            results += await run_in_threadpool(store_file, request.state.contributor, store, item.filename, content)
        return await run_in_threadpool(page, request, results=results)

    def store_file(contributor: int, store: uploads.RideStore, name: str, data: bytes | None) -> list[tuple[str, str]]:
        results: list[tuple[str, str]] = []
        try:
            if data is None:
                raise uploads.Rejected(f"larger than {uploads.MAX_FILE_BYTES // (1024 * 1024)} MB")
            for inner_name, inner in uploads.fit_files(name, data):
                try:
                    ride = uploads.check_fit(inner)
                    stored = store.store(ride, clock())
                except uploads.Rejected as exc:
                    results.append((inner_name, f"not stored: {exc}"))
                    continue
                when = ride.started.astimezone(zone).strftime("%b %-d, %Y %-I:%M %p")
                results.append((inner_name, f"stored: ride of {when}" if stored else f"already uploaded: ride of {when}"))
                if stored:
                    log.info("contributor %s uploaded ride %s (%d bytes)", contributor, ride.ride_id, len(inner))
        except uploads.Rejected as exc:
            results.append((name, f"not stored: {exc}"))
        return results

    @router.post("/delete")
    async def delete(request: Request) -> Response:
        form = await request.form(max_files=0, max_fields=5)
        ride_id = str(form.get("ride", ""))

        def act() -> Response:
            try:
                deleted = uploads.RideStore(bucket, request.state.contributor).delete(ride_id)
            except uploads.Rejected as exc:
                return page(request, error=str(exc), status=400)
            log.info("contributor %s deleted ride %s (%d files)", request.state.contributor, ride_id, deleted)
            return RedirectResponse(f"{base}/?done=deleted", status_code=303)

        return await run_in_threadpool(act)

    @app.get(base, include_in_schema=False)
    def no_slash() -> Response:
        return RedirectResponse(f"{base}/", status_code=308)

    app.include_router(router)
    return app
