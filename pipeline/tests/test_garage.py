"""The garage page: Access checks, form posts, and changes through the garage database role.

Web tests skip unless the packages in pipeline/garage/requirements.txt are installed; the ones
that touch a database also need $RANDOSENSE_TEST_DATABASE_URL (see test_setup_db).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

try:
    import jwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from fastapi.testclient import TestClient

    from pipeline.garage.app import Settings, create_app
    from pipeline.garage.auth import AccessConfig, AccessDenied, AccessVerifier, same_origin
except ImportError:  # pragma: no cover - see pipeline/garage/requirements.txt
    TestClient = None

from pipeline.tests.test_setup_db import DatabaseTestCase, build_dumont, ts

TEAM = "example.cloudflareaccess.com"
AUD = "a" * 64
EMAIL = "rider@example.com"
BASE = "/randosense/garage"
ORIGIN = {"origin": "http://testserver"}

needs_web = unittest.skipUnless(TestClient, "install pipeline/garage/requirements.txt to run garage tests")


def _key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


if TestClient:
    KEY = _key()
    OTHER_KEY = _key()


def token(key=None, **claims) -> str:
    now = datetime.now(timezone.utc)
    body = {"aud": [AUD], "iss": f"https://{TEAM}", "email": EMAIL, "iat": now,
            "exp": now + timedelta(hours=1), "sub": "user"}
    body.update(claims)
    body = {k: v for k, v in body.items() if v is not None}
    return jwt.encode(body, key or KEY, algorithm="RS256", headers={"kid": "k1"})


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _claims() -> bytes:
    exp = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp())
    return json.dumps({"aud": AUD, "iss": f"https://{TEAM}", "email": EMAIL, "iat": exp - 3600,
                       "exp": exp}).encode()


def hmac_token(secret: bytes) -> str:
    signing_input = f"{_b64(json.dumps({'alg': 'HS256', 'typ': 'JWT'}).encode())}.{_b64(_claims())}"
    signature = hmac.new(secret, signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64(signature)}"


def unsigned_token() -> str:
    return f"{_b64(json.dumps({'alg': 'none', 'typ': 'JWT'}).encode())}.{_b64(_claims())}."


def verifier() -> AccessVerifier:
    config = AccessConfig(team_domain=TEAM, audience=AUD, allowed_emails=frozenset({EMAIL}))
    return AccessVerifier(config, signing_key=lambda _token: KEY.public_key())


def headers(**extra) -> dict[str, str]:
    return {"Cf-Access-Jwt-Assertion": token(), **extra}


@needs_web
class AccessVerifierTests(unittest.TestCase):
    def test_accepts_a_token_from_access_for_an_allowed_user(self) -> None:
        self.assertEqual(verifier().verify(token()), EMAIL)

    def test_email_match_ignores_case(self) -> None:
        self.assertEqual(verifier().verify(token(email="Rider@Example.com")), EMAIL)

    def test_rejects(self) -> None:
        public_pem = KEY.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        cases = {
            "missing": None,
            "garbage": "not-a-jwt",
            "other key": token(OTHER_KEY),
            "other audience": token(aud=["b" * 64]),
            "other issuer": token(iss="https://evil.cloudflareaccess.com"),
            "expired": token(exp=datetime.now(timezone.utc) - timedelta(minutes=5)),
            "no expiry": token(exp=None),
            "other user": token(email="someone@example.com"),
            "no email": token(email=None),
            # Algorithm confusion: HMAC "signed" with the public key must not pass.
            "hs256": hmac_token(public_pem),
            "unsigned": unsigned_token(),
        }
        for name, value in cases.items():
            with self.subTest(name), self.assertRaises(AccessDenied):
                verifier().verify(value)

    def test_needs_full_configuration(self) -> None:
        for config in (
            AccessConfig("", AUD, frozenset({EMAIL})),
            AccessConfig(TEAM, "", frozenset({EMAIL})),
            AccessConfig(TEAM, AUD, frozenset()),
        ):
            with self.subTest(config=config), self.assertRaises(ValueError):
                AccessVerifier(config, signing_key=lambda _t: KEY.public_key())

    def test_same_origin(self) -> None:
        self.assertTrue(same_origin("https://hunterandmarykate.org", "hunterandmarykate.org"))
        self.assertTrue(same_origin("http://127.0.0.1:8080", "127.0.0.1:8080"))
        for origin in (None, "", "null", "https://evil.example", "https://hunterandmarykate.org.evil.example"):
            with self.subTest(origin=origin):
                self.assertFalse(same_origin(origin, "hunterandmarykate.org"))


def no_database():
    raise AssertionError("the database must not be reached")


@needs_web
class GuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(create_app(Settings(base_path=BASE), verifier(), no_database))

    def test_refuses_to_run_without_access(self) -> None:
        with self.assertRaises(ValueError):
            create_app(Settings(), None, no_database)

    def test_health_check_is_open(self) -> None:
        self.assertEqual(self.client.get("/healthz").text, "ok")

    def test_everything_else_needs_an_access_token(self) -> None:
        for method, path in (("get", f"{BASE}/"), ("post", f"{BASE}/check"), ("get", "/docs"),
                             ("get", "/openapi.json"), ("get", "/")):
            with self.subTest(path=path):
                response = getattr(self.client, method)(path, headers=ORIGIN)
                self.assertEqual(response.status_code, 403)

    def test_rejects_cross_site_posts(self) -> None:
        for origin in ({}, {"origin": "https://evil.example"}, {"origin": "null"}):
            with self.subTest(origin=origin):
                response = self.client.post(f"{BASE}/check", data={"bike": "dumont", "psi:rear": "60"},
                                            headers=headers(**origin))
                self.assertEqual(response.status_code, 403)


@needs_web
class GaragePageTests(DatabaseTestCase):
    """The page against a real database, connected as the garage role."""

    def setUp(self) -> None:
        super().setUp()
        build_dumont(self)
        self.sql("SELECT setup.set_firmware('xiao-1', 'packet-v1', %s)", ts("2026-12-11T09:00:00"))
        self.sql("INSERT INTO setup.tires (name, model) VALUES ('spare 26', 'Marathon Racer')")
        self.sql("INSERT INTO setup.sensors (name) VALUES ('xiao-2')")
        import psycopg

        self.now = ts("2026-12-14T15:00:00")
        app = create_app(Settings(base_path=BASE), verifier(),
                         lambda: psycopg.connect(self.garage_url()), clock=lambda: self.now)
        self.client = TestClient(app)

    def post(self, path: str, data: dict[str, str]):
        return self.client.post(f"{BASE}{path}", data=data, headers=headers(**ORIGIN), follow_redirects=False)

    def current_psi(self, tire: str):
        row = self.sql(
            "SELECT pressure_psi FROM setup.tire_pressure tp JOIN setup.tires t ON t.id = tp.tire_id"
            " WHERE t.name = %s AND tp.valid @> %s", tire, self.now).fetchone()
        return row and row[0]

    def test_shows_the_current_setup(self) -> None:
        response = self.client.get(f"{BASE}/", headers=headers())
        self.assertEqual(response.status_code, 200)
        page = response.text
        for text in ("dumont", "front left", "rear swing arm, removable clamp", "95", "packet-v1",
                     'name="psi:rear" value="60', "xiao-2", "spare 26", "Recent changes"):
            self.assertIn(text, page)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertIn("frame-ancestors 'none'", response.headers["content-security-policy"])

    def test_redirects_the_bare_path(self) -> None:
        response = self.client.get(BASE, headers=headers(), follow_redirects=False)
        self.assertEqual(response.headers["location"], f"{BASE}/")

    def test_records_pressures(self) -> None:
        response = self.post("/check", {"bike": "dumont", "psi:fl": "55", "psi:fr": "55", "psi:rear": "60"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], f"{BASE}/?done=pressure")
        self.assertEqual((self.current_psi("fl"), self.current_psi("rear")), (55, 60))
        # Unchanged rear still logged as a check now.
        self.assertEqual(self.one(
            "SELECT count(*) FROM setup.tire_pressure tp JOIN setup.tires t ON t.id = tp.tire_id"
            " WHERE t.name = 'rear'"), 2)
        self.assertIn("Pressures recorded.", self.client.get(f"{BASE}/?done=pressure", headers=headers()).text)

    def test_refuses_unlikely_pressures(self) -> None:
        for psi in ("abc", "1", "500", "NaN", "inf", ""):
            with self.subTest(psi=psi):
                response = self.post("/check", {"bike": "dumont", "psi:rear": psi})
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.current_psi("rear"), 60)

    def test_refuses_a_tire_not_on_the_bike(self) -> None:
        response = self.post("/check", {"bike": "dumont", "psi:spare 26": "60"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("spare 26 not on dumont", response.text)
        self.assertIsNone(self.current_psi("spare 26"))

    def test_shows_database_refusals(self) -> None:
        self.now = ts("2026-12-01T00:00:00")  # same moment as the recorded pressures
        response = self.post("/check", {"bike": "dumont", "psi:rear": "50"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("already has a change", response.text)

    def test_remove_and_reinstall_the_same_mount(self) -> None:
        self.assertEqual(self.post("/sensor/remove", {"sensor": "xiao-1"}).status_code, 303)
        self.assertIsNone(self.one("SELECT setup.sensor_bike_at('xiao-1', %s)", self.now))
        page = self.client.get(f"{BASE}/", headers=headers()).text
        self.assertIn("No sensor installed", page)
        self.assertIn('name="mount_method" value="removable clamp"', page)

        self.now += timedelta(hours=2)
        response = self.post("/sensor/install", {
            "sensor": "xiao-1", "bike": "dumont", "mount_location": "rear swing arm",
            "mount_method": "removable clamp", "axle": "rear", "axle_offset_mm": "95",
            "attached_to": "wheel_side", "orientation": "", "notes": ""})
        self.assertEqual(response.status_code, 303)
        setup = self.one("SELECT setup.resolve_setup('dumont', %s)", self.now)
        self.assertEqual(setup["sensors"][0]["axle_offset_mm"], 95)
        self.assertIsNone(setup["sensors"][0]["orientation"])
        recent = self.client.get(f"{BASE}/", headers=headers()).text
        self.assertIn("xiao-1 removed from dumont", recent)

    def test_install_needs_location_and_method(self) -> None:
        response = self.post("/sensor/install", {"sensor": "xiao-2", "bike": "dumont", "mount_location": "",
                                                 "mount_method": "strap"})
        self.assertEqual(response.status_code, 400)

    def test_mount_a_spare_tire(self) -> None:
        response = self.post("/tire", {"tire": "spare 26", "wheel": "dumont rear"})
        self.assertEqual(response.status_code, 303)
        setup = self.one("SELECT setup.resolve_setup('dumont', %s)", self.now)
        rear = next(w for w in setup["wheels"] if w["position"] == "rear")
        self.assertEqual(rear["tire"]["name"], "spare 26")

    def test_unknown_names_are_reported(self) -> None:
        response = self.post("/tire", {"tire": "nope", "wheel": "dumont rear"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("no tire named", response.text)

    def test_unknown_wheel_position(self) -> None:
        response = self.post("/wheel", {"wheel": "dumont rear", "bike": "dumont", "position": "sidecar"})
        self.assertEqual(response.status_code, 400)

    def test_records_total_mass_in_pounds_or_kilograms(self) -> None:
        response = self.post("/check", {"bike": "dumont", "mass": "240", "unit": "lb"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], f"{BASE}/?done=load")
        self.assertEqual(self.one("SELECT total_kg FROM setup.bike_load WHERE valid @> %s", self.now), Decimal("108.86"))
        page = self.client.get(f"{BASE}/?done=load", headers=headers()).text
        for text in ("Total mass recorded.", "108.9 kg", "(240 lb)", 'value="240.0"', "dumont total mass 108.86 kg"):
            self.assertIn(text, page)
        self.now += timedelta(days=1)
        self.assertEqual(self.post("/check", {"bike": "dumont", "mass": "110", "unit": "kg"}).status_code, 303)
        self.assertEqual(self.one("SELECT total_kg FROM setup.bike_load WHERE valid @> %s", self.now), Decimal("110.00"))
        self.assertEqual(self.one("SELECT count(*) FROM setup.bike_load"), 2)  # the earlier mass is kept as history

    def test_records_pressures_and_mass_in_one_step(self) -> None:
        response = self.post("/check", {"bike": "dumont", "psi:fl": "55", "psi:fr": "55", "psi:rear": "50",
                                        "mass": "240", "unit": "lb"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], f"{BASE}/?done=check")
        self.assertEqual(self.current_psi("rear"), 50)
        self.assertEqual(self.one("SELECT total_kg FROM setup.bike_load WHERE valid @> %s", self.now), Decimal("108.86"))
        # Same moment for both: separate records, one change.
        self.assertEqual(self.one("SELECT lower(valid) FROM setup.bike_load"), self.now)
        self.assertIn("Pressures and total mass recorded.",
                      self.client.get(f"{BASE}/?done=check", headers=headers()).text)
        # A blank mass keeps the current one and records only the pressures.
        self.now += timedelta(days=1)
        response = self.post("/check", {"bike": "dumont", "psi:rear": "60", "mass": "", "unit": "lb"})
        self.assertEqual(response.headers["location"], f"{BASE}/?done=pressure")
        self.assertEqual(self.one("SELECT count(*) FROM setup.bike_load"), 1)
        self.assertEqual(self.current_psi("rear"), 60)

    def test_a_bad_value_records_nothing(self) -> None:
        for form in ({"psi:rear": "50", "mass": "heavy", "unit": "lb"},
                     {"psi:rear": "500", "mass": "240", "unit": "lb"},
                     {"psi:spare 26": "50", "mass": "240", "unit": "lb"}):
            with self.subTest(form=form):
                response = self.post("/check", {"bike": "dumont", **form})
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.current_psi("rear"), 60)
        self.assertEqual(self.one("SELECT count(*) FROM setup.bike_load"), 0)

    def test_refuses_unlikely_masses(self) -> None:
        for mass, unit in (("5", "kg"), ("1000", "lb"), ("heavy", "lb"), ("100", "stone")):
            with self.subTest(mass=mass, unit=unit):
                response = self.post("/check", {"bike": "dumont", "mass": mass, "unit": unit})
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.post("/check", {"bike": "nope", "mass": "100", "unit": "kg"}).status_code, 400)
        self.assertEqual(self.one("SELECT count(*) FROM setup.bike_load"), 0)

    def test_escapes_names(self) -> None:
        self.sql("INSERT INTO setup.bikes (name) VALUES ('<script>alert(1)</script>')")
        page = self.client.get(f"{BASE}/", headers=headers()).text
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;", page)


if __name__ == "__main__":
    unittest.main()
