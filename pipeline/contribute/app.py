"""The contributor page: upload rides, see and delete your own, and keep your bike's setup.

Plain HTML forms; no JavaScript. Behind its own Cloudflare Access application, and the app
verifies the Access token itself (``pipeline.access``). Who may use it is ``setup.contributors``:
a verified email with no contributor row gets a "not set up yet" page. The contributor's ID, never
their email, is what reaches storage and logs.

The map (``/map/``) is the contributor's own map, built by ``pipeline.gold --contributor-maps``
into the contributor bucket: their rides only, every privacy area removed, aggregates only. It
is framed by a page with the navigation and served sandboxed (its scripts run in an opaque
origin, so they can reach nothing of the page's), with only the map's own sources allowed.

The setup screen (``/setup/``) changes setup history through the ``setup.*`` functions
(``pipeline.setup_store``), on a connection acting for the signed-in contributor, so row-level
security keeps every name and row to their own. Additions take a "since" date, so rides already
uploaded resolve to the right setup; quick changes (pressures, removing the sensor) are recorded
at the moment they are sent.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import psycopg
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from pipeline import contrib, setup_store
from pipeline.access import HEADER, AccessDenied, AccessVerifier, same_origin
from pipeline.contribute import uploads

log = logging.getLogger("contribute")

TEMPLATE_DIR = Path(__file__).with_name("templates")
# One form post: Cloudflare's own request limit on its free plan. Files are checked one at a time,
# so at most one (up to MAX_FILE_BYTES) is held in memory.
MAX_REQUEST_BYTES = 100 * 1024 * 1024
READ_CHUNK = 1 << 20
# The contributor's map: Leaflet from unpkg (pinned with SRI in the page), base tiles from ArcGIS,
# its inline script and styles. Sandboxed to an opaque origin; framed only by this page.
MAP_CSP = (
    "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' https://unpkg.com;"
    " style-src 'unsafe-inline' https://unpkg.com; img-src https://server.arcgisonline.com https://unpkg.com data:;"
    " frame-ancestors 'self'"
)
SETUP_DONE = {
    "bike": "Bike added.",
    "wheel": "Wheel added.",
    "tire": "Tire added.",
    "suspension": "Suspension recorded.",
    "pressure": "Pressures recorded.",
    "installed": "Sensor installed.",
    "removed": "Sensor removed.",
}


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


@contextmanager
def acting(connect: Callable[[], psycopg.Connection], contributor: int) -> Iterator[psycopg.Connection]:
    """A connection acting for one contributor: the database limits it to their rows."""
    with connect() as conn:
        conn.execute("SELECT set_config('randosense.contributor', %s, false)", (str(contributor),))
        yield conn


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
    templates.env.filters["label"] = lambda text: str(text).replace("_", " ")

    def headers(response: Response) -> Response:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "same-origin"
        if response.headers.get("content-security-policy") == MAP_CSP:  # the map frame
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            response.headers["Content-Security-Policy"] = MAP_CSP
        else:
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none';"
                " frame-src 'self'"
            )
        return response

    def run_in_bucket(check: Callable[[], bool]) -> bool:
        try:
            return check()
        except Exception:  # noqa: BLE001 - a storage hiccup shows "no map yet", not an error page
            log.warning("could not reach the contributor bucket", exc_info=True)
            return False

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

    # --- map -----------------------------------------------------------------------------------

    @router.get("/map/")
    def map_index(request: Request) -> Response:
        has_map = request.state.contributor != contrib.OWNER and run_in_bucket(
            lambda: bucket.exists(contrib.map_key(request.state.contributor)))
        return templates.TemplateResponse(request, "map.html", {"base": base, "has_map": has_map})

    @router.get("/map/frame")
    def map_frame(request: Request) -> Response:
        page = (None if request.state.contributor == contrib.OWNER
                else bucket.get(contrib.map_key(request.state.contributor)))
        if page is None:
            return PlainTextResponse("No map yet.", status_code=404)
        return Response(page, media_type="text/html; charset=utf-8", headers={"Content-Security-Policy": MAP_CSP})

    @router.get("/map", include_in_schema=False)
    def map_no_slash() -> Response:
        return RedirectResponse(f"{base}/map/", status_code=308)

    # --- setup screen --------------------------------------------------------------------------

    def since(form: Any) -> datetime:
        """The form's "since" date as the start of that day in the page's timezone; empty is now."""
        text = str(form.get("since", "")).strip()
        now = clock()
        if not text:
            return now
        try:
            day = date.fromisoformat(text)
        except ValueError:
            raise setup_store.ChangeRefused("the date is not a date") from None
        at = datetime.combine(day, time(0), zone)
        if at > now:
            raise setup_store.ChangeRefused("the date is in the future")
        return at

    def setup_page(request: Request, *, error: str | None = None, status: int = 200) -> Response:
        now = clock()
        with acting(connect, request.state.contributor) as conn:
            data = setup_store.overview(conn, now)
        return templates.TemplateResponse(request, "setup.html", {
            **data, "base": base, "error": error, "done": SETUP_DONE.get(request.query_params.get("done", "")),
            "positions": setup_store.POSITIONS, "attachments": setup_store.ATTACHMENTS,
            "suspension_types": setup_store.SUSPENSION_TYPES, "casings": setup_store.CASINGS,
            "today": now.astimezone(zone).date().isoformat(),
        }, status_code=status)

    def setup_change(request: Request, done: str, action: Callable[[psycopg.Connection], None]) -> Response:
        try:
            with acting(connect, request.state.contributor) as conn:
                action(conn)
        except setup_store.ChangeRefused as exc:
            return setup_page(request, error=str(exc), status=400)
        except psycopg.errors.UniqueViolation:
            return setup_page(request, error="You already have one with that name.", status=400)
        except (psycopg.errors.NoDataFound, psycopg.errors.InvalidParameterValue,
                psycopg.errors.IntegrityError) as exc:
            return setup_page(request, error=exc.diag.message_primary or str(exc), status=400)
        log.info("contributor %s: %s", request.state.contributor, done)
        return RedirectResponse(f"{base}/setup/?done={done}", status_code=303)

    async def setup_form(request: Request, done: str,
                         build: Callable[[Any], Callable[[psycopg.Connection], None]]) -> Response:
        form = await request.form(max_files=0, max_fields=40)
        try:
            action = build(form)
        except setup_store.ChangeRefused as exc:
            return await run_in_threadpool(setup_page, request, error=str(exc), status=400)
        return await run_in_threadpool(setup_change, request, done, action)

    def field(form: Any, name: str) -> str:
        return str(form.get(name, "")).strip()

    @router.get("/setup/")
    def setup_index(request: Request) -> Response:
        return setup_page(request)

    @router.post("/setup/bike")
    async def setup_bike(request: Request) -> Response:
        return await setup_form(request, "bike", lambda form: (
            lambda conn, name=field(form, "name"): setup_store.add_bike(conn, name)))

    @router.post("/setup/wheel")
    async def setup_wheel(request: Request) -> Response:
        def build(form: Any):
            etrto = setup_store.parse_number(form.get("etrto_bead_seat_mm"), "bead seat diameter",
                                             Decimal(150), Decimal(700))
            at = since(form)
            return lambda conn: setup_store.add_wheel(conn, field(form, "bike"), field(form, "position"),
                                                      field(form, "name"), etrto, at)
        return await setup_form(request, "wheel", build)

    @router.post("/setup/tire")
    async def setup_tire(request: Request) -> Response:
        def build(form: Any):
            width = setup_store.parse_number(form.get("width_mm"), "tire width", Decimal(10),
                                             Decimal(130))
            psi = setup_store.parse_psi(field(form, "psi")) if field(form, "psi") else None
            at = since(form)
            return lambda conn: setup_store.add_tire(conn, field(form, "wheel"), field(form, "name"),
                                                     field(form, "model"), width, field(form, "casing"), psi, at)
        return await setup_form(request, "tire", build)

    @router.post("/setup/suspension")
    async def setup_suspension(request: Request) -> Response:
        def build(form: Any):
            pivot = setup_store.parse_number(form.get("pivot_offset_mm"), "pivot distance",
                                             Decimal(-2000), Decimal(2000), allow_zero=False)
            at = since(form)
            return lambda conn: setup_store.set_wheel_suspension(conn, field(form, "bike"), field(form, "position"),
                                                                 field(form, "suspension_type"), pivot, at)
        return await setup_form(request, "suspension", build)

    @router.post("/setup/pressure")
    async def setup_pressure(request: Request) -> Response:
        def build(form: Any):
            values = {key[4:]: setup_store.parse_psi(str(v)) for key, v in form.items() if key.startswith("psi:")}
            now = clock()
            return lambda conn: setup_store.set_pressures(conn, field(form, "bike"), values, now)
        return await setup_form(request, "pressure", build)

    @router.post("/setup/sensor/install")
    async def setup_install(request: Request) -> Response:
        def build(form: Any):
            offset = setup_store.parse_number(form.get("axle_offset_mm"), "distance from the axle",
                                              Decimal(-3000), Decimal(3000))
            at = since(form)
            return lambda conn: setup_store.install_sensor(
                conn, field(form, "sensor"), field(form, "bike"), field(form, "mount_location"),
                field(form, "mount_method"), field(form, "axle"), offset, field(form, "attached_to"),
                field(form, "orientation") or None, field(form, "notes") or None, at)
        return await setup_form(request, "installed", build)

    @router.post("/setup/sensor/remove")
    async def setup_remove(request: Request) -> Response:
        def build(form: Any):
            now = clock()
            return lambda conn: setup_store.remove_sensor(conn, field(form, "sensor"), now)
        return await setup_form(request, "removed", build)

    @router.get("/setup", include_in_schema=False)
    def setup_no_slash() -> Response:
        return RedirectResponse(f"{base}/setup/", status_code=308)

    @app.get(base, include_in_schema=False)
    def no_slash() -> Response:
        return RedirectResponse(f"{base}/", status_code=308)

    app.include_router(router)
    return app
