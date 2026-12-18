"""The contributor page: FIT checks, storage in the contributor bucket, and the web app.

The FIT files here are real (a tiny encoder below), so the checks run through fitdecode with
every CRC verified. Web tests skip unless pipeline/contribute/requirements.txt is installed.
"""

from __future__ import annotations

import io
import struct
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline import contrib  # noqa: E402
from pipeline.contribute import uploads  # noqa: E402
from pipeline.tests.test_update import MemoryBucket  # noqa: E402

try:
    from fastapi.testclient import TestClient

    from pipeline.access import AccessConfig, AccessVerifier
    from pipeline.contribute.app import Settings, create_app
    from pipeline.tests.test_garage import AUD, KEY, TEAM, token
except ImportError:  # pragma: no cover - see pipeline/contribute/requirements.txt
    TestClient = None

needs_web = unittest.skipUnless(TestClient, "install pipeline/contribute/requirements.txt to run these tests")

FIT_EPOCH = datetime(1989, 12, 31, tzinfo=timezone.utc)
START = datetime(2026, 12, 21, 15, 0, 0, tzinfo=timezone.utc)
CRC_TABLE = (0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00, 0x2800, 0xE401,
             0xA001, 0x6C00, 0x7800, 0xB401, 0x5000, 0x9C01, 0x8801, 0x4400)


def fit_crc(data: bytes) -> int:
    crc = 0
    for byte in data:
        for nibble in (byte & 0xF, byte >> 4):
            tmp = CRC_TABLE[crc & 0xF]
            crc = ((crc >> 4) & 0x0FFF) ^ tmp ^ CRC_TABLE[nibble]
    return crc


def definition(local: int, global_num: int, fields, developer=()) -> bytes:
    header = 0x40 | local | (0x20 if developer else 0)
    body = struct.pack("<BBHB", 0, 0, global_num, len(fields))
    body += b"".join(struct.pack("BBB", *f) for f in fields)
    if developer:
        body += bytes([len(developer)]) + b"".join(struct.pack("BBB", *f) for f in developer)
    return bytes([header]) + body


def tiny_fit(created: datetime = START, field_name: str = "randoSense_vibration_rms_mg",
             file_type: int = 4, records: int = 3) -> bytes:
    """A minimal FIT activity: file_id, one developer field, and a few records carrying it."""
    stamp = int((created - FIT_EPOCH).total_seconds())
    name = field_name.encode() + b"\0"
    data = definition(0, 0, [(0, 1, 0x00), (4, 4, 0x86)]) + bytes([0]) + struct.pack("<BI", file_type, stamp)
    data += definition(1, 207, [(3, 1, 0x02)]) + bytes([1, 0])
    data += definition(2, 206, [(0, 1, 0x02), (1, 1, 0x02), (2, 1, 0x02), (3, len(name), 0x07)])
    data += bytes([2]) + bytes([0, 0, 0x84]) + name
    data += definition(3, 20, [(253, 4, 0x86)], developer=[(0, 2, 0)])
    for i in range(records):
        data += bytes([3]) + struct.pack("<IH", stamp + i, 120 + i)
    header = struct.pack("<BBHI4s", 14, 0x20, 2132, len(data), b".FIT")
    header += struct.pack("<H", fit_crc(header))
    return header + data + struct.pack("<H", fit_crc(header + data))


def zipped(*files: tuple[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files:
            archive.writestr(name, data)
    return buffer.getvalue()


class CheckFitTests(unittest.TestCase):
    def test_accepts_a_randosense_activity(self) -> None:
        ride = uploads.check_fit(tiny_fit())
        self.assertEqual((ride.ride_id, ride.started), ("20261221T150000Z", START))

    def test_rejects(self) -> None:
        good = tiny_fit()
        damaged = bytearray(good)
        damaged[40] ^= 0xFF
        cases = {
            "not FIT": b"hello world, definitely not a FIT file",
            "empty": b"",
            "damaged": bytes(damaged),
            "damaged at the end": good[:-1] + bytes([good[-1] ^ 1]),
            "two files": good + good,
            "truncated": good[:-10],
            "other field": tiny_fit(field_name="other_app_field"),
            "not an activity": tiny_fit(file_type=1),
            "no records": tiny_fit(records=0),
        }
        for name, data in cases.items():
            with self.subTest(name), self.assertRaises(uploads.Rejected):
                uploads.check_fit(data)

    def test_opens_garmin_connect_zips(self) -> None:
        self.assertEqual(uploads.fit_crc(tiny_fit()), 0)
        files = list(uploads.fit_files("export.zip", zipped(("123_ACTIVITY.fit", tiny_fit()))))
        self.assertEqual([name for name, _ in files], ["export.zip: 123_ACTIVITY.fit"])
        self.assertEqual(uploads.check_fit(files[0][1]).ride_id, "20261221T150000Z")
        self.assertEqual(list(uploads.fit_files("ride.fit", b"x")), [("ride.fit", b"x")])
        for data in (zipped(("notes.txt", b"hi")), b"PK not really a zip"):
            with self.assertRaises(uploads.Rejected):
                list(uploads.fit_files("export.zip", data))


class RideStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bucket = MemoryBucket("randosense-contrib")
        self.bucket.exists = lambda key: key in self.bucket.data  # type: ignore[attr-defined]
        self.store = uploads.RideStore(self.bucket, 2)
        self.now = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)  # MemoryBucket's objects are 2026-12-15T00:00Z

    def test_stores_under_the_contributor_and_skips_exact_repeats(self) -> None:
        ride = uploads.check_fit(tiny_fit())
        self.assertTrue(self.store.store(ride, self.now))
        self.assertEqual(list(self.bucket.data), [contrib.fit_key(2, "20261221T150000Z", ride.sha256)])
        self.assertFalse(self.store.store(ride, self.now))
        [stored] = self.store.rides()
        self.assertEqual((stored.ride_id, stored.started), ("20261221T150000Z", START))

    def test_daily_limit(self) -> None:
        for i in range(uploads.DAILY_LIMIT):
            self.store.store(uploads.check_fit(tiny_fit(START + timedelta(days=i))), self.now)
        with self.assertRaises(uploads.Rejected):
            self.store.store(uploads.check_fit(tiny_fit(START - timedelta(days=1))), self.now)
        later = self.now + timedelta(days=2)
        self.assertTrue(self.store.store(uploads.check_fit(tiny_fit(START - timedelta(days=1))), later))

    def test_delete_removes_every_upload_of_one_ride_only(self) -> None:
        self.store.store(uploads.check_fit(tiny_fit()), self.now)
        self.store.store(uploads.check_fit(tiny_fit(records=5)), self.now)  # the same ride, a new file
        self.store.store(uploads.check_fit(tiny_fit(START + timedelta(days=1))), self.now)
        self.bucket.data[contrib.fit_key(3, "20261221T150000Z", "0" * 64)] = b"someone else"
        self.assertEqual(self.store.delete("20261221T150000Z"), 2)
        self.assertEqual([r.ride_id for r in self.store.rides()], ["20261222T150000Z"])
        self.assertIn(contrib.fit_key(3, "20261221T150000Z", "0" * 64), self.bucket.data)
        for bad in ("../3/20261221T150000Z", "", "a/b"):
            with self.assertRaises(uploads.Rejected):
                self.store.delete(bad)

    def test_the_owner_has_nothing_to_upload(self) -> None:
        with self.assertRaises(uploads.Rejected):
            uploads.RideStore(self.bucket, contrib.OWNER)


class FakeConnection:
    """What the page asks the database: setup.contributor_for_email(email)."""

    def __init__(self, contributors: dict[str, int]) -> None:
        self.contributors = contributors
        self.row = None

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        pass

    def execute(self, sql: str, params):
        assert sql == "SELECT setup.contributor_for_email(%s)", sql
        self.row = (self.contributors.get(params[0]),)
        return self

    def fetchone(self):
        return self.row


BASE = "/randosense/contribute"
ORIGIN = {"origin": "http://testserver"}
FRIEND = "friend@example.com"


@needs_web
class PageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bucket = MemoryBucket("randosense-contrib")
        self.bucket.exists = lambda key: key in self.bucket.data  # type: ignore[attr-defined]
        verifier = AccessVerifier(AccessConfig(TEAM, AUD, None), signing_key=lambda _t: KEY.public_key())
        people = {FRIEND: 2, "owner@example.com": 1}
        app = create_app(Settings(), verifier, lambda: FakeConnection(people), self.bucket,
                         clock=lambda: datetime(2026, 12, 15, 12, tzinfo=timezone.utc))
        self.client = TestClient(app)

    def as_user(self, email: str = FRIEND, **extra) -> dict[str, str]:
        return {"Cf-Access-Jwt-Assertion": token(email=email), **extra}

    def upload(self, *files: tuple[str, bytes], email: str = FRIEND, headers=None):
        return self.client.post(f"{BASE}/upload", files=[("fit", f) for f in files],
                                headers=headers if headers is not None else self.as_user(email, **ORIGIN))

    def test_access_and_contributor_rows_decide_who_gets_in(self) -> None:
        self.assertEqual(self.client.get(f"{BASE}/").status_code, 403)
        self.assertEqual(self.client.get(f"{BASE}/", headers={"Cf-Access-Jwt-Assertion": token(aud=["b" * 64])}).status_code, 403)
        stranger = self.client.get(f"{BASE}/", headers=self.as_user("stranger@example.com"))
        self.assertEqual(stranger.status_code, 403)
        self.assertIn("Not set up yet", stranger.text)
        page = self.client.get(f"{BASE}/", headers=self.as_user())
        self.assertEqual(page.status_code, 200)
        self.assertIn("No rides uploaded yet", page.text)
        self.assertIn("default-src 'none'", page.headers["content-security-policy"])
        self.assertEqual(self.client.get("/healthz").text, "ok")

    def test_upload_list_and_delete(self) -> None:
        response = self.upload(("ride.fit", tiny_fit()), ("export.zip", zipped(("1_ACTIVITY.fit", tiny_fit(START + timedelta(days=1))))),
                               ("junk.fit", b"not a FIT file at all"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("stored: ride of Dec 21, 2026 9:00 AM", response.text)
        self.assertIn("export.zip: 1_ACTIVITY.fit", response.text)
        self.assertIn("not stored: not a FIT file", response.text)
        self.assertEqual(sorted(contrib.parse_fit_key(k)[:2] for k in self.bucket.data),
                         [(2, "20261221T150000Z"), (2, "20261222T150000Z")])
        self.assertIn("already uploaded", self.upload(("again.fit", tiny_fit())).text)

        deleted = self.client.post(f"{BASE}/delete", data={"ride": "20261221T150000Z"},
                                   headers=self.as_user(**ORIGIN), follow_redirects=False)
        self.assertEqual(deleted.status_code, 303)
        self.assertEqual([contrib.parse_fit_key(k)[1] for k in self.bucket.data], ["20261222T150000Z"])

    def test_refuses_cross_site_posts_and_oversized_requests(self) -> None:
        self.assertEqual(self.upload(("ride.fit", tiny_fit()), headers=self.as_user()).status_code, 403)
        self.assertEqual(self.upload(("ride.fit", tiny_fit()),
                                     headers=self.as_user(origin="https://evil.example")).status_code, 403)
        big = self.client.post(f"{BASE}/upload", content=b"x",
                               headers=self.as_user(**ORIGIN, **{"content-length": str(200 * 1024 * 1024),
                                                                 "content-type": "multipart/form-data; boundary=x"}))
        self.assertEqual(big.status_code, 413)
        self.assertEqual(self.bucket.data, {})

    def test_the_owner_sees_no_upload_form(self) -> None:
        page = self.client.get(f"{BASE}/", headers=self.as_user("owner@example.com"))
        self.assertIn("come from Garmin Connect automatically", page.text)
        self.assertNotIn('name="fit"', page.text)
        self.assertEqual(self.upload(("ride.fit", tiny_fit()), email="owner@example.com").status_code, 400)
        self.assertEqual(self.bucket.data, {})

    def test_map_tab_serves_only_your_own_map_sandboxed(self) -> None:
        self.assertIn("No map yet", self.client.get(f"{BASE}/map/", headers=self.as_user()).text)
        self.assertEqual(self.client.get(f"{BASE}/map/frame", headers=self.as_user()).status_code, 404)
        self.bucket.data[contrib.map_key(2)] = b"<html>friend's map</html>"
        self.bucket.data[contrib.map_key(3)] = b"<html>someone else's map</html>"
        page = self.client.get(f"{BASE}/map/", headers=self.as_user())
        self.assertIn(f'src="{BASE}/map/frame"', page.text)
        self.assertIn('sandbox="allow-scripts"', page.text)
        self.assertIn("frame-src 'self'", page.headers["content-security-policy"])
        frame = self.client.get(f"{BASE}/map/frame", headers=self.as_user())
        self.assertEqual(frame.text, "<html>friend's map</html>")
        self.assertTrue(frame.headers["content-security-policy"].startswith("sandbox allow-scripts;"))
        self.assertIn("frame-ancestors 'self'", frame.headers["content-security-policy"])
        self.assertEqual(frame.headers["x-frame-options"], "SAMEORIGIN")
        owner = self.client.get(f"{BASE}/map/frame", headers=self.as_user("owner@example.com"))
        self.assertEqual(owner.status_code, 404)  # the owner's maps are the private ones in gold
        self.assertEqual(self.client.get(f"{BASE}/map/frame").status_code, 403)

    def test_refuses_to_start_without_verification(self) -> None:
        with self.assertRaises(ValueError):
            create_app(Settings(), None, lambda: None, self.bucket)


try:
    import psycopg

    from pipeline.ride_setup import resolve_ride
    from pipeline.tests.test_ride_setup import make_run
    from pipeline.tests.test_setup_db import CONTRIBUTOR_PASSWORD, CONTRIBUTOR_ROLE, DatabaseTestCase, build_dumont
except ImportError:  # pragma: no cover
    DatabaseTestCase = unittest.TestCase  # type: ignore[misc,assignment]


@needs_web
class SetupPageTests(DatabaseTestCase):
    """The setup screen against a real database, connected as randosense_contributor."""

    NOW = datetime(2026, 12, 22, 18, tzinfo=timezone.utc)

    def setUp(self) -> None:
        super().setUp()
        build_dumont(self)  # the owner's own setup, which the friend must never see or touch
        self.friend = self.one("SELECT setup.add_contributor('friend@example.com')")
        with self.conn.transaction():
            self.sql("SELECT set_config('randosense.contributor', %s, true)", str(self.friend))
            self.sql("INSERT INTO setup.sensors (name) VALUES ('xiao-2')")
        url = self.role_url(CONTRIBUTOR_ROLE, CONTRIBUTOR_PASSWORD)
        verifier = AccessVerifier(AccessConfig(TEAM, AUD, None), signing_key=lambda _t: KEY.public_key())
        app = create_app(Settings(), verifier, lambda: psycopg.connect(url, autocommit=True),
                         MemoryBucket("randosense-contrib"), clock=lambda: self.NOW)
        self.client = TestClient(app)
        self.headers = {"Cf-Access-Jwt-Assertion": token(email=FRIEND), **ORIGIN}

    def post(self, path: str, data: dict, status: int = 303):
        response = self.client.post(f"{BASE}/setup/{path}", data=data, headers=self.headers, follow_redirects=False)
        self.assertEqual(response.status_code, status, response.text[-500:])
        return response

    def friend_setup(self, at: datetime):
        with self.conn.transaction():
            self.sql("SELECT set_config('randosense.contributor', %s, true)", str(self.friend))
            return self.one("SELECT setup.resolve_setup('dumont', %s)", at)

    def test_onboarding_end_to_end(self) -> None:
        page = self.client.get(f"{BASE}/setup/", headers=self.headers)
        self.assertIn("Getting set up", page.text)
        self.assertNotIn("q45", page.text)  # the owner's bikes are not theirs to see

        self.post("bike", {"name": "dumont"})  # the owner's name, but theirs is separate
        self.post("wheel", {"bike": "dumont", "position": "rear", "name": "dumont rear",
                            "etrto_bead_seat_mm": "622", "since": "2026-12-01"})
        self.post("tire", {"wheel": "dumont rear", "name": "rear", "model": "GP5000", "width_mm": "28",
                           "casing": "tubeless", "psi": "70", "since": "2026-12-01"})
        self.post("suspension", {"bike": "dumont", "position": "rear", "suspension_type": "swing_arm",
                                 "pivot_offset_mm": "400", "since": "2026-12-01"})
        self.post("sensor/install", {"sensor": "xiao-2", "bike": "dumont", "mount_location": "chainstay",
                                     "mount_method": "zip ties", "axle": "rear", "axle_offset_mm": "100",
                                     "attached_to": "wheel_side", "since": "2026-12-10"})

        setup = self.friend_setup(datetime(2026, 12, 15, tzinfo=timezone.utc))
        [wheel] = setup["wheels"]
        self.assertEqual((wheel["tire"]["model"], float(wheel["tire"]["pressure_psi"]), wheel["suspension"]["type"]),
                         ("GP5000", 70.0, "swing_arm"))
        self.assertEqual(float(setup["sensors"][0]["wheel_motion_ratio"]), 0.75)
        # "since" is the start of that day in the page's timezone (America/Chicago)
        self.assertEqual(self.friend_setup(datetime(2026, 12, 10, 5, 59, tzinfo=timezone.utc))["sensors"], [])
        self.assertEqual(len(self.friend_setup(datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc))["sensors"]), 1)

        # A ride they uploaded before entering any of this now resolves to it.
        self.sql("SELECT setup.set_privacy_ready(%s)", self.friend)
        with tempfile.TemporaryDirectory() as temp:
            ride = resolve_ride(self.conn, make_run(Path(temp), f"c{self.friend}-20261214T150000Z",
                                                    "2026-12-14T15:00:00Z"))
        self.assertEqual((ride["status"], ride["sensor"], ride["bike"]), ("resolved", "xiao-2", "dumont"))

        page = self.client.get(f"{BASE}/setup/", headers=self.headers)
        self.assertNotIn("Getting set up", page.text)
        self.assertIn("motion ratio 0.75", page.text)
        self.assertIn("rear suspension: swing arm, pivot 400 mm", page.text)
        self.post("pressure", {"bike": "dumont", "psi:rear": "65"})
        self.post("sensor/remove", {"sensor": "xiao-2"})

        # The owner's setup is untouched (resolve_ride left this session acting for the friend).
        self.sql("SELECT set_config('randosense.contributor', '1', false)")
        owner = self.one("SELECT setup.resolve_setup('dumont', %s)", self.NOW)
        self.assertEqual([w["tire"]["model"] for w in owner["wheels"]], ["Marathon Racer"] * 3)
        self.assertEqual(len(owner["sensors"]), 1)

    def test_refusals_are_shown_and_change_nothing(self) -> None:
        self.post("bike", {"name": "dumont"})
        self.assertIn("already have one with that name", self.post("bike", {"name": "dumont"}, 400).text)
        self.assertIn("in the future", self.post("wheel", {"bike": "dumont", "position": "rear", "name": "w",
                                                           "etrto_bead_seat_mm": "622", "since": "2026-12-30"}, 400).text)
        self.assertIn("bead seat", self.post("wheel", {"bike": "dumont", "position": "rear", "name": "w",
                                                       "etrto_bead_seat_mm": "abc"}, 400).text)
        self.post("wheel", {"bike": "dumont", "position": "rear", "name": "w", "etrto_bead_seat_mm": "622"})
        self.post("suspension", {"bike": "dumont", "position": "rear", "suspension_type": "swing_arm",
                                 "pivot_offset_mm": "400"})
        refused = self.post("sensor/install", {"sensor": "xiao-2", "bike": "dumont", "mount_location": "x",
                                               "mount_method": "y", "axle": "rear", "axle_offset_mm": "500",
                                               "attached_to": "wheel_side"}, 400)
        self.assertIn("is not on its swing arm", refused.text)
        # The owner's bike is not theirs: no such bike, and nothing is added.
        self.post("wheel", {"bike": "q45", "position": "rear", "name": "w2", "etrto_bead_seat_mm": "622"}, 400)
        self.assertEqual(self.one("SELECT count(*) FROM setup.wheels WHERE contributor_id = %s", self.friend), 1)
        self.assertEqual(self.friend_setup(self.NOW)["sensors"], [])
        self.assertEqual(self.one("SELECT count(*) FROM setup.wheels WHERE contributor_id = 1"), 3)

    def test_cross_site_posts_are_refused(self) -> None:
        response = self.client.post(f"{BASE}/setup/bike", data={"name": "x"},
                                    headers={"Cf-Access-Jwt-Assertion": token(email=FRIEND)})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.one("SELECT count(*) FROM setup.bikes WHERE contributor_id = %s", self.friend), 0)


if __name__ == "__main__":
    unittest.main()
