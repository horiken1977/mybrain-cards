"""api/today.py：GET /api/today の試験。GitHub・Vercel には触れない（読む所は偽物に差し替える）。

実行：cd 90.mybrain/cards && python3 -m unittest tests/test_today.py -v
"""
import io
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from datetime import datetime, timezone
from http.server import HTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "api"))
import today  # noqa: E402

# 2026-12-07 00:30 JST = 2026-12-06 15:30 UTC。JST の日付で計画を引くことの確認を兼ねる
NOW = datetime(2026, 12, 6, 15, 30, tzinfo=timezone.utc)
PLAN_PATH = "plans/2026-12-07.json"
FAKE_PAT = "fake-pat-for-today-test"

QUESTION = {
    "card": "架空のカード.md", "qtype": "apply", "title": "架空の題", "book": "架空の本",
    "text": "架空の問い", "fields": ["text"],
}


def plan_reader(plan, status=200, calls=None):
    def reader(path, token):
        if calls is not None:
            calls.append((path, token))
        body = plan if isinstance(plan, bytes) else json.dumps(plan, ensure_ascii=False).encode("utf-8")
        return status, body
    return reader


class HandleTodayTest(unittest.TestCase):
    def test_returns_questions_for_jst_date(self):
        calls = []
        plan = {"date": "2026-12-07", "questions": [QUESTION], "notice": {"state": "sent"}}
        status, obj, result, extra = today.handle_today(NOW, plan_reader(plan, calls=calls), env={})
        self.assertEqual((status, result, extra), (200, "ok", {"questions": 1}))
        self.assertEqual(obj, {"date": "2026-12-07", "questions": [QUESTION]})
        self.assertEqual(calls, [(PLAN_PATH, "")])

    def test_notice_and_watchdog_marks_are_not_returned(self):
        plan = {"date": "2026-12-07", "questions": [QUESTION],
                "notice": {"state": "claimed"}, "watchdog": {"state": "claimed"}}
        _, obj, _, _ = today.handle_today(NOW, plan_reader(plan), env={})
        self.assertEqual(set(obj), {"date", "questions"})

    def test_extra_keys_and_wrong_types_in_a_question_are_dropped(self):
        q = dict(QUESTION, secret="x", title=123, fields=["text", 5])
        plan = {"questions": [q, "not a dict", {"title": "card がない"}]}
        _, obj, _, extra = today.handle_today(NOW, plan_reader(plan), env={})
        self.assertEqual(obj["questions"], [{"card": "架空のカード.md", "qtype": "apply", "book": "架空の本",
                                              "text": "架空の問い", "fields": ["text"]}])
        self.assertEqual(extra, {"questions": 1})

    def test_test_mode_is_passed_through_only_when_true(self):
        _, obj, _, _ = today.handle_today(NOW, plan_reader({"questions": [QUESTION], "test": True}), env={})
        self.assertIs(obj["test"], True)
        _, obj, _, _ = today.handle_today(NOW, plan_reader({"questions": [QUESTION], "test": "yes"}), env={})
        self.assertNotIn("test", obj)

    def test_no_plan_today_is_200_empty_not_an_error(self):
        status, obj, result, extra = today.handle_today(NOW, plan_reader(b"", status=404), env={})
        self.assertEqual((status, obj, result, extra),
                         (200, {"date": "2026-12-07", "questions": []}, "no_plan", {"questions": 0}))

    def test_plan_made_only_by_watchdog_has_no_questions(self):
        status, obj, result, _ = today.handle_today(NOW, plan_reader({"watchdog": {"state": "claimed"}}), env={})
        self.assertEqual((status, obj["questions"], result), (200, [], "no_plan"))

    def test_nothing_due_plan_is_empty_with_ok(self):
        plan = {"date": "2026-12-07", "questions": [], "notice": {"state": "nothing_due"}}
        status, obj, result, _ = today.handle_today(NOW, plan_reader(plan), env={})
        self.assertEqual((status, obj["questions"], result), (200, [], "ok"))

    def test_github_error_is_502_with_upstream_status(self):
        for code in (401, 403, 429, 500):
            status, obj, result, extra = today.handle_today(NOW, plan_reader(b"", status=code), env={})
            self.assertEqual((status, obj, result, extra),
                             (502, {"ok": False, "error": "upstream_error"}, "upstream_error", {"upstream": code}))

    def test_network_failure_is_502_with_exception_type_only(self):
        def reader(path, token):
            raise urllib.error.URLError("detail with %s" % FAKE_PAT)
        status, obj, result, extra = today.handle_today(NOW, reader, env={"GITHUB_PAT": FAKE_PAT})
        self.assertEqual((status, result, extra), (502, "upstream_error", {"upstream": 0, "error": "URLError"}))
        self.assertNotIn(FAKE_PAT, json.dumps(obj) + json.dumps(extra))

    def test_broken_plan_is_502_invalid_plan(self):
        for body, kind in ((b"{not json", "JSONDecodeError"), (b"[1]", "NotObject"),
                           (b'{"questions": "x"}', "QuestionsNotList"), (b"\xff\xfe", "UnicodeDecodeError")):
            status, obj, result, extra = today.handle_today(NOW, plan_reader(body), env={})
            self.assertEqual((status, obj["error"], result, extra), (502, "invalid_plan", "invalid_plan", {"error": kind}))

    def test_token_is_passed_to_reader_when_set(self):
        calls = []
        today.handle_today(NOW, plan_reader({"questions": []}, calls=calls), env={"GITHUB_PAT": FAKE_PAT})
        self.assertEqual(calls, [(PLAN_PATH, FAKE_PAT)])

    def test_question_count_is_capped(self):
        plan = {"questions": [dict(QUESTION, card="c%d.md" % i) for i in range(today.MAX_QUESTIONS + 5)]}
        _, obj, _, _ = today.handle_today(NOW, plan_reader(plan), env={})
        self.assertEqual(len(obj["questions"]), today.MAX_QUESTIONS)


class HttpTest(unittest.TestCase):
    """実際の HTTP で、番号・見出し・ログ1行を確かめる（ローカルの偽サーバー。外へは出ない）。"""

    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), today.handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, method, reader):
        buf = io.StringIO()
        with mock.patch.object(today, "github_read", reader), redirect_stdout(buf):
            req = urllib.request.Request("http://127.0.0.1:%d/api/today" % self.port, method=method)
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    code, headers, body = r.status, r.headers, r.read()
            except urllib.error.HTTPError as e:
                code, headers, body = e.code, e.headers, e.read()
        return code, headers, body, buf.getvalue()

    def test_get_ok_logs_one_line(self):
        code, headers, body, log = self.request("GET", plan_reader({"questions": [QUESTION]}))
        # 配備先の時刻は今日なので、計画の日付は今日（JST）。偽の reader はどの日付でも同じ計画を返す
        self.assertEqual(code, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("application/json", headers["Content-Type"])
        self.assertEqual(json.loads(body)["questions"], [QUESTION])
        lines = log.strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("cards-today: utc="), lines[0])
        self.assertIn(" status=200 result=ok questions=1", lines[0])
        self.assertNotIn(QUESTION["card"], log)
        self.assertNotIn(QUESTION["text"], log)

    def test_no_plan_is_200_and_logged(self):
        code, _, body, log = self.request("GET", plan_reader(b"", status=404))
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["questions"], [])
        self.assertIn(" status=200 result=no_plan questions=0", log)

    def test_upstream_failure_logs_http_number(self):
        code, _, body, log = self.request("GET", plan_reader(b"", status=403))
        self.assertEqual(code, 502)
        self.assertEqual(json.loads(body), {"ok": False, "error": "upstream_error"})
        self.assertIn(" status=502 result=upstream_error upstream=403", log)

    def test_unexpected_exception_is_500_internal_error(self):
        with mock.patch.object(today, "handle_today", side_effect=RuntimeError("boom with detail")):
            buf = io.StringIO()
            with redirect_stdout(buf):
                req = urllib.request.Request("http://127.0.0.1:%d/api/today" % self.port, method="GET")
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    urllib.request.urlopen(req, timeout=5)
        self.assertEqual(cm.exception.code, 500)
        self.assertIn(" status=500 result=internal_error error=RuntimeError", buf.getvalue())
        self.assertNotIn("boom", buf.getvalue())

    def test_other_methods_are_405_with_allow_and_no_github_call(self):
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"):
            calls = []
            code, headers, body, log = self.request(method, plan_reader({}, calls=calls))
            self.assertEqual(code, 405, method)
            self.assertEqual(headers["Allow"], "GET")
            self.assertEqual(calls, [])
            self.assertIn(" status=405 result=method_not_allowed", log)
            if method == "HEAD":
                self.assertEqual(body, b"")


if __name__ == "__main__":
    unittest.main()
