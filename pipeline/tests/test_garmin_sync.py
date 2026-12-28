from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.bronze import activity_key, fit_key, pull  # noqa: E402
from pipeline.garmin_sync import FileTokens, extract_fit, sync  # noqa: E402
from pipeline.r2 import sign  # noqa: E402

EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
AWS_KEY = "AKIAIOSFODNN7EXAMPLE"
AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"


class SignatureTests(unittest.TestCase):
    """The worked examples in AWS's Signature Version 4 documentation for S3."""

    now = datetime(2013, 5, 24, tzinfo=timezone.utc)

    def signature(self, url: str, headers: dict[str, str]) -> str:
        signed = sign("GET", url, headers, EMPTY_SHA256, AWS_KEY, AWS_SECRET, self.now, region="us-east-1")
        return signed["Authorization"].rsplit("Signature=", 1)[1]

    def test_get_object(self) -> None:
        self.assertEqual(
            self.signature("https://examplebucket.s3.amazonaws.com/test.txt", {"Range": "bytes=0-9"}),
            "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41",
        )

    def test_list_objects(self) -> None:
        self.assertEqual(
            self.signature("https://examplebucket.s3.amazonaws.com/?max-keys=2&prefix=J", {}),
            "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7",
        )


def fit_bytes(body: bytes) -> bytes:
    return b"\x0e\x10\x00\x00\x00\x00\x00\x00.FIT" + body


def zipped(name: str, data: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(name, data)
    return out.getvalue()


class FakeBucket:
    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}
        self.modified: dict[str, str] = {}
        self.gets: list[str] = []

    def list(self, prefix: str = "") -> list[str]:
        return sorted(k for k in self.data if k.startswith(prefix))

    def objects(self, prefix: str = "") -> list[dict]:
        return [{"key": k, "size": len(self.data[k]), "last_modified": self.modified[k]} for k in self.list(prefix)]

    def put(self, key: str, data: bytes, content_type: str = "") -> None:
        if key.startswith("fit/") and key in self.data:
            raise AssertionError(f"overwrote locked {key}")
        self.data[key] = data
        self.modified[key] = f"2026-12-15T00:00:{len(self.modified):02d}Z"

    def get(self, key: str) -> bytes | None:
        self.gets.append(key)
        return self.data.get(key)


class FakeGarmin:
    def __init__(self, activities: dict[str, bytes]) -> None:
        self.files = activities
        self.downloads: list[str] = []
        self.listed: tuple = ()

    def get_activities_by_date(self, startdate, enddate=None, activitytype=None, sortorder=None):
        self.listed = (startdate, enddate, activitytype)
        return [{"activityId": int(i), "startTimeLocal": "2026-12-11 12:00:00",
                 "activityType": {"typeKey": "road_biking"}} for i in self.files]

    def download_activity(self, activity_id, dl_fmt=None):
        self.downloads.append(activity_id)
        return zipped(f"{activity_id}_ACTIVITY.fit", self.files[activity_id])

    gear = [{"displayName": "Dumont"}]
    gear_calls: list = []

    def get_activity_gear(self, activity_id):
        self.gear_calls = self.gear_calls + [activity_id]
        return self.gear

    weather_down = False
    weather_calls: list = []

    def get_activity_weather(self, activity_id):
        self.weather_calls = self.weather_calls + [activity_id]
        if self.weather_down:
            raise OSError("weather service down")
        return {"windSpeed": 12, "windDirection": 270, "issueDate": "2026-12-11T18:00:00"}


class SyncTests(unittest.TestCase):
    def run_sync(self, garmin: FakeGarmin, bucket: FakeBucket, **kwargs) -> dict[str, int]:
        return sync(garmin, bucket, garmin.download_activity, today=date(2026, 12, 15), log=lambda _: None, **kwargs)

    def test_stores_each_activity_once_unchanged(self) -> None:
        ride = fit_bytes(b"ride one")
        garmin, bucket = FakeGarmin({"101": ride}), FakeBucket()
        counts = self.run_sync(garmin, bucket)
        self.assertEqual(garmin.listed, ("2026-12-10", "2026-12-15", "cycling"))
        key = fit_key("101", hashlib.sha256(ride).hexdigest())
        self.assertEqual(bucket.data[key], ride)  # the file itself, out of the zip
        record = json.loads(bucket.data[activity_key("101")])
        self.assertEqual((record["fit"], record["gear"]), ([key], [{"displayName": "Dumont"}]))
        self.assertEqual((counts["stored"], counts["unchanged"]), (1, 0))

        counts = self.run_sync(garmin, bucket)  # nothing new: not even downloaded again
        self.assertEqual(garmin.downloads, ["101"])
        self.assertEqual((counts["stored"], counts["unchanged"]), (0, 1))

    def test_recheck_keeps_the_old_file_and_adds_a_changed_one(self) -> None:
        garmin, bucket = FakeGarmin({"101": fit_bytes(b"first")}), FakeBucket()
        self.run_sync(garmin, bucket)
        counts = self.run_sync(garmin, bucket, recheck=True)
        self.assertEqual((counts["changed"], counts["unchanged"]), (0, 1))
        garmin.files["101"] = fit_bytes(b"edited on Garmin")
        counts = self.run_sync(garmin, bucket, recheck=True)
        self.assertEqual(counts["changed"], 1)
        self.assertEqual(len(bucket.list("fit/101/")), 2)
        self.assertEqual(len(json.loads(bucket.data[activity_key("101")])["fit"]), 2)

    def test_weather_is_fetched_once_and_backfilled_and_retried(self) -> None:
        from pipeline.bronze import weather_key

        garmin, bucket = FakeGarmin({"101": fit_bytes(b"one")}), FakeBucket()
        garmin.weather_down = True
        counts = self.run_sync(garmin, bucket)
        self.assertEqual((counts["stored"], counts["weather"]), (1, 0))  # the ride is stored anyway
        self.assertNotIn(weather_key("101"), bucket.data)
        garmin.weather_down = False
        counts = self.run_sync(garmin, bucket)  # an already-stored ride gets its weather
        self.assertEqual((counts["unchanged"], counts["weather"]), (1, 1))
        self.assertEqual(json.loads(bucket.data[weather_key("101")])["windDirection"], 270)
        self.run_sync(garmin, bucket)
        self.assertEqual(garmin.weather_calls, ["101", "101"])  # not fetched again once stored
        self.assertNotIn(weather_key("101"), [k for k in bucket.list("activities/")])

    def test_gear_corrected_in_garmin_connect_reaches_the_description(self) -> None:
        garmin, bucket = FakeGarmin({"101": fit_bytes(b"one")}), FakeBucket()
        self.run_sync(garmin, bucket)
        self.assertEqual(self.run_sync(garmin, bucket)["regeared"], 0)  # unchanged gear: not rewritten
        garmin.gear = [{"displayName": "Cruz Q45"}]
        counts = self.run_sync(garmin, bucket)
        self.assertEqual((counts["regeared"], counts["unchanged"]), (1, 1))
        record = json.loads(bucket.data[activity_key("101")])
        self.assertEqual(record["gear"], [{"displayName": "Cruz Q45"}])
        self.assertEqual(record["fit"], bucket.list("fit/101/"))

    def test_gear_is_not_rechecked_for_old_rides(self) -> None:
        garmin, bucket = FakeGarmin({"101": fit_bytes(b"one")}), FakeBucket()
        self.run_sync(garmin, bucket)
        garmin.gear_calls = []
        sync(garmin, bucket, garmin.download_activity, today=date(2027, 1, 30), log=lambda _: None)
        self.assertEqual(garmin.gear_calls, [])

    def test_describes_a_file_stored_before_a_crash(self) -> None:
        ride = fit_bytes(b"ride")
        garmin, bucket = FakeGarmin({"101": ride}), FakeBucket()
        bucket.data[fit_key("101", hashlib.sha256(ride).hexdigest())] = ride
        counts = self.run_sync(garmin, bucket)
        self.assertEqual((garmin.downloads, counts["described"]), ([], 1))

    def test_extract_fit(self) -> None:
        ride = fit_bytes(b"x")
        self.assertEqual(extract_fit(zipped("1_ACTIVITY.fit", ride)), ride)
        self.assertEqual(extract_fit(ride), ride)
        with self.assertRaises(ValueError):
            extract_fit(zipped("1.gpx", b"<gpx/>"))
        with self.assertRaises(ValueError):
            extract_fit(b"<html>sign in</html>")


class PullTests(unittest.TestCase):
    def test_pulls_the_newest_file_once_under_its_ingest_name(self) -> None:
        garmin, bucket = FakeGarmin({"101": fit_bytes(b"first"), "102": fit_bytes(b"other")}), FakeBucket()
        sync(garmin, bucket, garmin.download_activity, today=date(2026, 12, 15), log=lambda _: None)
        garmin.files["101"] = fit_bytes(b"edited on Garmin")
        sync(garmin, bucket, garmin.download_activity, today=date(2026, 12, 15), recheck=True, log=lambda _: None)
        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp) / "bronze"
            counts = pull(bucket, local, log=lambda _: None)
            self.assertEqual((counts["activities"], counts["pulled"]), (2, 2))
            self.assertEqual((local / "101_ACTIVITY.fit").read_bytes(), fit_bytes(b"edited on Garmin"))
            self.assertEqual(json.loads((local / "102.json").read_text())["activity_id"], "102")
            self.assertEqual(json.loads((local / "102.weather.json").read_text())["windSpeed"], 12)
            self.assertEqual(counts["weather"], 2)
            bucket.gets.clear()
            counts = pull(bucket, local, log=lambda _: None)
            self.assertEqual((counts["pulled"], counts["unchanged"], bucket.gets), (0, 2, []))

    def test_a_rewritten_description_is_pulled_again(self) -> None:
        garmin, bucket = FakeGarmin({"101": fit_bytes(b"one")}), FakeBucket()
        sync(garmin, bucket, garmin.download_activity, today=date(2026, 12, 15), log=lambda _: None)
        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp) / "bronze"
            pull(bucket, local, log=lambda _: None)
            garmin.gear = [{"displayName": "Cruz Q45"}]
            sync(garmin, bucket, garmin.download_activity, today=date(2026, 12, 15), log=lambda _: None)
            counts = pull(bucket, local, log=lambda _: None)
            self.assertEqual((counts["pulled"], counts["described"]), (0, 1))
            self.assertEqual(json.loads((local / "101.json").read_text())["gear"], [{"displayName": "Cruz Q45"}])

    def test_refuses_a_download_that_does_not_match_its_hash(self) -> None:
        bucket = FakeBucket()
        bucket.put(fit_key("101", "0" * 64), fit_bytes(b"not what the name says"))
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(ValueError):
                pull(bucket, Path(temp), log=lambda _: None)
            self.assertFalse((Path(temp) / "101_ACTIVITY.fit").exists())


class TokenFileTests(unittest.TestCase):
    def test_saved_readable_only_by_the_user(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tokens = FileTokens(Path(temp) / "garmin")
            tokens.save('{"di_token": "t"}')
            self.assertEqual(tokens.load(), '{"di_token": "t"}')
            self.assertEqual(tokens.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(tokens.path.parent.stat().st_mode & 0o777, 0o700)


if __name__ == "__main__":
    unittest.main()
