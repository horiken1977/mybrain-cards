"""api/cron_morning.py：同じ日に何回呼ばれても、メールは1通だけ（二重送信の防ぎ方）の試験。GitHub・Gmail には触れない。

今までは今日（JST）の daily-question の実行が Actions にあれば起こさない形だった。Actions をやめたので、
`plans/<日付>.json` の notice の印（claimed・sent・unknown）で止める（設計書_cards.md:48・:55）。

実行：cd 90.mybrain/cards && python3 -m unittest discover -s tests -p 'test_cron_guard.py' -v
"""
import contextlib
import io
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from test_cron_morning import ENV, GOOD, FakeGitHub, FakeMailer, make_store, three_cards  # noqa: E402
import cron_morning  # noqa: E402

JST = timezone(timedelta(hours=9))
# 朝の3回（JST の 06・08・10 時台）と、日付をまたいだ翌朝
RUNS = [datetime(2026, 12, 8, 6, 5, tzinfo=JST), datetime(2026, 12, 8, 8, 20, tzinfo=JST),
        datetime(2026, 12, 8, 10, 40, tzinfo=JST)]
NEXT_DAY = datetime(2026, 12, 9, 6, 5, tzinfo=JST)


def call(gh, mailer, now):
    with contextlib.redirect_stdout(io.StringIO()):
        return cron_morning.run(GOOD, dict(ENV), now, make_store(gh), mailer)


class OncePerDayTest(unittest.TestCase):
    def test_three_calls_in_a_day_send_one_mail(self):
        gh, mailer = FakeGitHub(three_cards()), FakeMailer()
        results = [call(gh, mailer, now)[1]["result"] for now in RUNS]
        self.assertEqual(results, ["sent", "already", "already"])
        self.assertEqual(len(mailer.calls), 1)

    def test_the_next_day_sends_again(self):
        gh, mailer = FakeGitHub(three_cards()), FakeMailer()
        for now in RUNS + [NEXT_DAY]:
            call(gh, mailer, now)
        self.assertEqual(len(mailer.calls), 2)
        self.assertEqual(json.loads(gh.files["plans/2026-12-09.json"][0])["notice"]["state"], "sent")

    def test_a_call_across_midnight_utc_uses_the_jst_date(self):
        # 06:05 JST は前日 21:05 UTC。JST の日付で計画のファイルを決める
        gh, mailer = FakeGitHub(three_cards()), FakeMailer()
        call(gh, mailer, datetime(2026, 12, 7, 21, 5, tzinfo=timezone.utc))
        self.assertIn("plans/2026-12-08.json", gh.files)
        self.assertNotIn("plans/2026-12-07.json", gh.files)

    def test_an_unknown_send_is_not_repeated_by_the_later_calls(self):
        from gmail_sender import SendUnknown
        gh = FakeGitHub(three_cards())
        mailer = FakeMailer(error=SendUnknown("届いたかは不明"))
        results = [call(gh, mailer, now)[1]["result"] for now in RUNS]
        self.assertEqual(results, ["unknown", "already", "already"])
        self.assertEqual(len(mailer.calls), 1)

    def test_a_failed_send_is_retried_by_the_next_call(self):
        from gmail_sender import GmailError
        gh = FakeGitHub(three_cards())
        failing, ok = FakeMailer(error=GmailError("送信が 500")), FakeMailer()
        self.assertEqual(call(gh, failing, RUNS[0])[1]["result"], "failed")
        self.assertEqual(call(gh, ok, RUNS[1])[1]["result"], "sent")
        self.assertEqual(call(gh, ok, RUNS[2])[1]["result"], "already")
        self.assertEqual((len(failing.calls), len(ok.calls)), (1, 1))


if __name__ == "__main__":
    unittest.main()
