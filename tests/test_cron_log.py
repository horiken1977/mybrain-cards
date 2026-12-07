"""lib/cron_log.py の試験。ネットワークには出ない。

実行：cd 90.mybrain/cards && python3 -m unittest tests/test_cron_log.py -v
"""
import io
import os
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import cron_log as cl  # noqa: E402

NOW = datetime(2026, 12, 6, 21, 0, 5, tzinfo=timezone.utc)  # JST は 2026-12-07 06:00:05
LINE_RE = re.compile(
    r"^[a-z0-9-]+: utc=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ jst=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+09:00"
    r" status=\d+ result=[A-Za-z0-9_.-]+( [a-z0-9_]+=[^\s=]+)*$")

# 設計書_cards.md §6 の result の名前（受け口ごと）
RESULTS = {
    "cards-morning": "unauthorized dry-run sent unknown failed already nothing_due server_not_configured internal_error",
    "cards-watchdog": "unauthorized dry-run ok alerted alert_failed already server_not_configured internal_error",
    "kindle-sync": ("unauthorized dry-run sent nothing_new unknown failed already conflict skipped "
                    "internal_error"),
}


class FormatLineTest(unittest.TestCase):
    def test_shape_matches_cron_common(self):
        line = cl.format_line("cards-morning", 200, "sent", NOW)
        self.assertEqual(
            line, "cards-morning: utc=2026-12-06T21:00:05Z jst=2026-12-07T06:00:05+09:00 status=200 result=sent")
        self.assertRegex(line, LINE_RE)

    def test_every_designed_result_name_passes_through(self):
        for prefix, names in RESULTS.items():
            for name in names.split():
                line = cl.format_line(prefix, 200, name, NOW)
                self.assertTrue(line.startswith(prefix + ": utc="), line)
                self.assertTrue(line.endswith(" result=%s" % name), line)
                self.assertRegex(line, LINE_RE)

    def test_http_status_is_logged_for_auth_failure_method_and_failure(self):
        self.assertIn(" status=401 result=unauthorized", cl.format_line("cards-morning", 401, "unauthorized", NOW))
        self.assertIn(" status=405 ", cl.format_line("cards-watchdog", 405, "method_not_allowed", NOW))
        # 外の API を呼ぶ所は HTTP の番号と誤りの種類を最初から出す（20261102_exam-card-web.md:180 の教訓）
        line = cl.format_line("kindle-sync", 502, "failed", NOW, {"reason": "HTTPError"})
        self.assertIn(" status=502 result=failed reason=HTTPError", line)

    def test_kindle_sync_counts_follow_in_order_and_none_is_skipped(self):
        line = cl.format_line("kindle-sync", 200, "sent", NOW, {"books": 3, "cards": 12, "skip": None})
        self.assertTrue(line.endswith(" result=sent books=3 cards=12"), line)
        self.assertRegex(line, LINE_RE)

    def test_zero_counts_are_kept(self):
        line = cl.format_line("kindle-sync", 200, "nothing_new", NOW, {"books": 0, "cards": 0})
        self.assertTrue(line.endswith(" books=0 cards=0"), line)

    def test_naive_time_is_treated_as_utc(self):
        line = cl.format_line("cards-morning", 200, "sent", datetime(2026, 12, 6, 21, 0, 5))
        self.assertIn("utc=2026-12-06T21:00:05Z jst=2026-12-07T06:00:05+09:00", line)

    def test_other_timezone_is_converted(self):
        line = cl.format_line("cards-morning", 200, "sent", NOW.astimezone(timezone(timedelta(hours=-5))))
        self.assertIn("utc=2026-12-06T21:00:05Z jst=2026-12-07T06:00:05+09:00", line)

    def test_bad_status_becomes_zero_not_an_exception(self):
        self.assertIn(" status=0 ", cl.format_line("cards-morning", None, "internal_error", NOW))
        self.assertIn(" status=0 ", cl.format_line("cards-morning", "abc", "internal_error", NOW))

    def test_injection_cannot_split_the_line_or_fake_a_field(self):
        line = cl.format_line("cards-morning", 200, "sent\nstatus=500", NOW,
                              {"reason": "a b\r\nresult=sent", "bad key": "x=y"})
        self.assertNotIn("\n", line)
        self.assertNotIn("\r", line)
        self.assertEqual(line.count(" result="), 1)
        self.assertEqual(line.count(" status="), 1)
        self.assertIn(" bad_key=x_y", line)

    def test_non_ascii_values_are_replaced_so_titles_cannot_leak(self):
        # 本の題名・問いは入れない決まりだが、紛れても日本語のまま出ない
        line = cl.format_line("kindle-sync", 200, "送信済み", NOW, {"reason": "本の題名"})
        self.assertNotRegex(line, r"[^\x00-\x7f]")

    def test_long_values_are_bounded(self):
        line = cl.format_line("cards-morning", 200, "sent", NOW, {"reason": "x" * 1000})
        self.assertLess(len(line), 400)

    def test_empty_value_is_a_dash(self):
        self.assertTrue(cl.format_line("cards-morning", 200, "", NOW).endswith(" result=-"))


class LogLineTest(unittest.TestCase):
    def test_prints_exactly_one_line_to_the_stream_and_returns_it(self):
        out = io.StringIO()
        line = cl.log_line("cards-watchdog", 200, "ok", now=NOW, stream=out)
        self.assertEqual(out.getvalue(), line + "\n")
        self.assertEqual(len(out.getvalue().splitlines()), 1)

    def test_default_stream_is_stdout(self):
        old, sys.stdout = sys.stdout, io.StringIO()
        try:
            cl.log_line("cards-morning", 401, "unauthorized", now=NOW)
            printed = sys.stdout.getvalue()
        finally:
            sys.stdout = old
        self.assertIn("status=401 result=unauthorized", printed)

    def test_default_time_is_now(self):
        out = io.StringIO()
        line = cl.log_line("cards-morning", 200, "sent", stream=out)
        self.assertRegex(line, LINE_RE)

    def test_a_broken_stream_does_not_raise(self):
        class Broken:
            def write(self, _):
                raise OSError("closed")

            def flush(self):
                raise OSError("closed")

        line = cl.log_line("cards-morning", 200, "sent", now=NOW, stream=Broken())
        self.assertIn("result=sent", line)


if __name__ == "__main__":
    unittest.main()
