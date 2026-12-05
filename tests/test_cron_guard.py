"""api/cron_morning.py：今日（JST）すでに daily-question が動いていれば起動しないことの試験。GitHub には触れない。

実行：cd 90.mybrain/cards && python3 -m unittest tests/test_cron_guard.py -v
"""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "api"))
import cron_morning  # noqa: E402

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 5, 8, 0, tzinfo=JST)
SECRET = "fake-cron-secret-guard-cards"
ENV = {"CRON_SECRET": SECRET, "GITHUB_PAT": "fake-pat"}
GOOD = "Bearer %s" % SECRET


def reader_with(created_list):
    return lambda url, headers: {"workflow_runs": [{"created_at": c} for c in created_list]}


class GuardTest(unittest.TestCase):
    def _call(self, reader):
        with mock.patch.dict(os.environ, ENV, clear=True), \
                mock.patch.object(cron_morning, "dispatch_workflow", return_value=204) as d:
            status, obj = cron_morning.handle_cron(GOOD, reader=reader, now=NOW)
        return status, obj, d.call_count

    def test_already_started_today_skips(self):
        status, obj, n = self._call(reader_with(["2026-12-05T07:01:42Z"]))
        self.assertEqual((status, obj["skipped"]), (200, "already_started_today"))
        self.assertEqual(n, 0)

    def test_only_previous_day_dispatches_once(self):
        status, obj, n = self._call(reader_with(["2026-12-03T21:00:30Z"]))
        self.assertEqual((status, obj.get("ok")), (200, True))
        self.assertEqual(n, 1)

    def test_unreadable_list_still_dispatches(self):
        status, obj, n = self._call(lambda url, headers: None)
        self.assertEqual(n, 1)

    def test_bad_secret_is_401_without_reading(self):
        reads = []
        with mock.patch.dict(os.environ, ENV, clear=True):
            status, _ = cron_morning.handle_cron("Bearer wrong", reader=lambda *a: reads.append(a), now=NOW)
        self.assertEqual(status, 401)
        self.assertEqual(reads, [])


if __name__ == "__main__":
    unittest.main()
