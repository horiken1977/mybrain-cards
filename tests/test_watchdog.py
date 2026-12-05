"""scripts/watchdog.py の試験。gh は偽物（実際の Issue は作らない）。

実行：cd 90.mybrain/cards && python3 -m unittest tests/test_watchdog.py
"""
import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import watchdog as wd  # noqa: E402

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 5, 10, 0, tzinfo=JST)


class FakeGh:
    def __init__(self, titles=None, fail_list=False):
        self.titles, self.fail_list, self.created = titles or [], fail_list, []

    def __call__(self, args, **kw):
        if args[:3] == ["gh", "issue", "list"]:
            if self.fail_list:
                raise subprocess.CalledProcessError(1, args)
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps([{"title": t} for t in self.titles]))
        if args[:3] == ["gh", "issue", "create"]:
            self.created.append(args)
            return subprocess.CompletedProcess(args, 0, stdout="")
        raise AssertionError("予期しない呼び出し")


class WatchdogTest(unittest.TestCase):
    def test_notice_present_creates_nothing(self):
        gh = FakeGh(titles=["想起テスト 2026-12-05"])
        self.assertEqual(wd.main(runner=gh, now=NOW), 0)
        self.assertEqual(gh.created, [])

    def test_notice_missing_opens_one_alert(self):
        gh = FakeGh(titles=["想起テスト 2026-12-04"])
        self.assertEqual(wd.main(runner=gh, now=NOW), 0)
        self.assertEqual(len(gh.created), 1)

    def test_gh_failure_is_reported(self):
        gh = FakeGh(fail_list=True)
        self.assertEqual(wd.main(runner=gh, now=NOW), 1)
        self.assertEqual(gh.created, [])


if __name__ == "__main__":
    unittest.main()
