"""The garage page: current setup of each bike, and quick changes from a phone.

Plain HTML forms, post-redirect-get; no JavaScript is needed. Changes are recorded at the
moment they are sent (backdating is for the command line, ``pipeline.setup --at``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from pipeline.garage import store
from pipeline.garage.auth import HEADER, AccessDenied, AccessVerifier, same_origin

log = logging.getLogger("garage")

TEMPLATE_DIR = Path(__file__).with_name("templates")
DONE_MESSAGES = {
    "pressure": "Pressures recorded.",
    "installed": "Sensor installed.",
    "removed": "Sensor removed.",
    "tire": "Tire mounted.",
    "wheel": "Wheel mounted.",
    "load": "Total mass recorded.",
}


@dataclass(frozen=True)
class Settings:
    base_path: str = "/randosense/garage"
    timezone: str = "America/Chicago"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def create_app(
    settings: Settings,
    verifier: AccessVerifier | None,
    connect: Callable[[], psycopg.Connection],
    *,
    allow_no_auth: bool = False,
    clock: Callable[[], datetime] = utc_now,
) -> FastAPI:
    """``verifier`` None is refused unless ``allow_no_auth`` (local development only)."""
    if verifier is None and not allow_no_auth:
        raise ValueError("refusing to serve the garage page without Access verification")
    base = settings.base_path.rstrip("/")
    zone = ZoneInfo(settings.timezone)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    router = APIRouter(prefix=base)

    def local(at: datetime | None) -> str:
        return at.astimezone(zone).strftime("%b %-d %H:%M") if at else ""

    templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
    templates.env.filters["local"] = local
    templates.env.filters["label"] = lambda text: str(text).replace("_", " ")

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> PlainTextResponse:
        return PlainTextResponse("ok")

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.url.path == "/healthz":
            return await call_next(request)
        if verifier is not None:
            try:
                # May fetch Access's signing keys, so off the event loop.
                request.state.user = await run_in_threadpool(verifier.verify, request.headers.get(HEADER))
            except AccessDenied as exc:
                log.warning("denied %s %s: %s", request.method, request.url.path, exc)
                return PlainTextResponse("Forbidden", status_code=403)
        else:
            request.state.user = "local development"
        if request.method not in ("GET", "HEAD") and not same_origin(
            request.headers.get("origin"), request.headers.get("host")
        ):
            return PlainTextResponse("Forbidden: cross-site form post", status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"
        )
        return response

    def page(request: Request, *, error: str | None = None, status: int = 200) -> Response:
        with connect() as conn:
            data = store.overview(conn, clock())
        done = DONE_MESSAGES.get(request.query_params.get("done", ""))
        return templates.TemplateResponse(
            request,
            "index.html",
            {**data, "base": base, "user": request.state.user, "done": done, "error": error,
             "positions": store.POSITIONS, "attachments": store.ATTACHMENTS},
            status_code=status,
        )

    def change(request: Request, done: str, action: Callable[[psycopg.Connection, datetime], None]) -> Response:
        try:
            with connect() as conn:
                action(conn, clock())
        except store.ChangeRefused as exc:
            return page(request, error=str(exc), status=400)
        except (psycopg.errors.NoDataFound, psycopg.errors.InvalidParameterValue,
                psycopg.errors.IntegrityError) as exc:
            return page(request, error=exc.diag.message_primary or str(exc), status=400)
        log.info("%s by %s", done, request.state.user)
        return RedirectResponse(f"{base}/?done={done}", status_code=303)

    @router.get("/")
    def index(request: Request) -> Response:
        return page(request)

    @router.post("/pressure")
    async def pressure(request: Request) -> Response:
        form = await request.form()
        bike = str(form.get("bike", ""))
        try:
            values = {key[4:]: store.parse_psi(str(v)) for key, v in form.items() if key.startswith("psi:")}
        except store.ChangeRefused as exc:
            return await run_in_threadpool(page, request, error=str(exc), status=400)
        return await run_in_threadpool(change, request, "pressure", lambda conn, now: store.set_pressures(conn, bike, values, now))

    @router.post("/load")
    async def load(request: Request) -> Response:
        form = await request.form()
        bike = str(form.get("bike", ""))
        try:
            kg = store.parse_mass(str(form.get("mass", "")), str(form.get("unit", "")))
        except store.ChangeRefused as exc:
            return await run_in_threadpool(page, request, error=str(exc), status=400)
        return await run_in_threadpool(change, request, "load", lambda conn, now: store.set_load(conn, bike, kg, now))

    @router.post("/sensor/install")
    async def install(request: Request) -> Response:
        form = await request.form()
        field = lambda name: (str(form.get(name, "")).strip() or None)  # noqa: E731
        try:
            offset = Decimal(field("axle_offset_mm")) if field("axle_offset_mm") else None
        except ArithmeticError:
            return await run_in_threadpool(page, request, error="axle offset must be a number of millimetres",
                                           status=400)
        return await run_in_threadpool(change, request, "installed", lambda conn, now: store.install_sensor(
            conn, field("sensor") or "", field("bike") or "", field("mount_location") or "",
            field("mount_method") or "", field("axle") or "", offset, field("attached_to") or "",
            field("orientation"), field("notes"), now))

    @router.post("/sensor/remove")
    async def remove(request: Request) -> Response:
        form = await request.form()
        sensor = str(form.get("sensor", ""))
        return await run_in_threadpool(change, request, "removed", lambda conn, now: store.remove_sensor(conn, sensor, now))

    @router.post("/tire")
    async def tire(request: Request) -> Response:
        form = await request.form()
        name, wheel = str(form.get("tire", "")), str(form.get("wheel", ""))
        return await run_in_threadpool(change, request, "tire", lambda conn, now: store.mount_tire(conn, name, wheel, now))

    @router.post("/wheel")
    async def wheel(request: Request) -> Response:
        form = await request.form()
        name, bike, position = (str(form.get(k, "")) for k in ("wheel", "bike", "position"))
        return await run_in_threadpool(change, request, "wheel", lambda conn, now: store.mount_wheel(conn, name, bike, position, now))

    @app.get(base, include_in_schema=False)
    def no_slash() -> Response:
        return RedirectResponse(f"{base}/", status_code=308)

    app.include_router(router)
    return app
