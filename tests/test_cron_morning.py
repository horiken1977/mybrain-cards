"""Tests for api/cron_morning.py（選んで書いて送る）。Run: cd 90.mybrain/cards && python3 -m unittest discover -s tests -p 'test_cron_morning.py' -v

通信はすべて偽物：GitHub は FakeGitHub（Contents・Git Trees の最小の写し。sha の食い違いは 409・422）、
Gmail は偽の mailer。鍵は作り話の文字列。カードも作り話（card_fixtures）。
設計：.claude/flows/20261204_vercel-only-design/設計書_cards.md §3-1（段1〜6）・§6（ログの行）。
"""
import base64
import contextlib
import io
import json
import os
import re
import sys
import unittest
from datetime import datetime, timezone
from unittest import mock

import card_fixtures as F

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "api"))
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import cron_morning  # noqa: E402
import github_store  # noqa: E402
import gmail_sender  # noqa: E402

SECRET = "fake-cron-secret-0123456789"
PAT = "fake-github-pat-9876543210"
MAIL_TO = "recipient@example.invalid"
ENV = {
    "CRON_SECRET": SECRET,
    "GITHUB_PAT": PAT,
    "MAIL_SEND_ENABLED": "1",
    "GMAIL_CLIENT_ID": "fake-client-id",
    "GMAIL_CLIENT_SECRET": "fake-client-secret",
    "GMAIL_REFRESH_TOKEN": "fake-refresh-token",
    "MAIL_FROM": "sender@example.invalid",
    "MAIL_TO": MAIL_TO,
    "RECALL_LIMIT": "2",
}
GOOD = "Bearer %s" % SECRET
NOW = datetime(2026, 12, 7, 21, 0, 5, tzinfo=timezone.utc)  # JST は 2026-12-08 06:00:05
PLAN = "plans/2026-12-08.json"
SECRET_VALUES = (SECRET, PAT, "fake-client-id", "fake-client-secret", "fake-refresh-token", MAIL_TO,
                 "sender@example.invalid")


def due_card(book):
    return F.make_card(claim="架空の主張", why="架空の理由", scene="- 架空の場面", history="",
                       status="要復習", next_review="2026-10-04", book=book)


class FakeGitHub:
    """GitHub の Contents API と Git Trees API の最小の写し。transport(method, url, headers, body) として渡す。"""

    def __init__(self, files=None):
        self.files = {}  # path -> (bytes, sha)
        self._n = 0
        self.calls = []  # (method, path_or_kind)
        self.puts = []  # (path, 書いた JSON)
        self.fail = {}  # (method, 部分文字列) -> 返す HTTP の番号
        self.before_put = []  # 次の PUT の直前に呼ぶ関数（他の起動の割り込みを写す）
        for path, data in (files or {}).items():
            self.put(path, data)

    def put(self, path, data):
        self._n += 1
        sha = "sha%04d" % self._n
        self.files[path] = (data if isinstance(data, bytes) else data.encode("utf-8"), sha)
        return sha

    def plan(self):
        item = self.files.get(PLAN)
        return json.loads(item[0].decode("utf-8")) if item else None

    def __call__(self, method, url, headers, body):
        assert url.startswith("https://api.github.com/repos/horiken1977/mybrain-cards/"), url
        assert headers["Authorization"] == "Bearer " + PAT
        rest = url.split("/repos/horiken1977/mybrain-cards/", 1)[1]
        from urllib.parse import unquote
        if rest.startswith("git/trees/"):
            self.calls.append((method, "trees"))
            if self._forced(method, "trees"):
                return self._forced(method, "trees"), b"{}"
            tree = [{"path": p, "type": "blob", "sha": s} for p, (_, s) in self.files.items() if "/" not in p]
            tree.append({"path": "docs", "type": "tree", "sha": "x"})
            return 200, json.dumps({"tree": tree}).encode()
        assert rest.startswith("contents/"), rest
        path = unquote(rest[len("contents/"):].split("?", 1)[0])
        self.calls.append((method, path))
        if self._forced(method, path):
            return self._forced(method, path), b"{}"
        if method == "GET":
            if path not in self.files:
                return 404, b"{}"
            data, sha = self.files[path]
            return 200, json.dumps({"content": base64.b64encode(data).decode(), "sha": sha}).encode()
        assert method == "PUT"
        if self.before_put:
            self.before_put.pop(0)()
        req = json.loads(body)
        data = base64.b64decode(req["content"])
        exists = path in self.files
        if exists and req.get("sha") != self.files[path][1]:
            return (409 if req.get("sha") else 422), b"{}"
        if not exists and req.get("sha"):
            return 422, b"{}"
        self.puts.append((path, json.loads(data.decode("utf-8")) if path.endswith(".json") else None))
        sha = self.put(path, data)
        return (200 if exists else 201), json.dumps({"content": {"sha": sha}}).encode()

    def _forced(self, method, key):
        for (m, part), status in self.fail.items():
            if m == method and part in key:
                return status
        return None


class FakeMailer:
    def __init__(self, error=None, events=None):
        self.error = error
        self.calls = []
        self.events = events

    def __call__(self, to, subject, body):
        self.calls.append((to, subject, body))
        if self.events is not None:
            self.events.append("mail")
        if self.error:
            raise self.error
        return "msg-id"


def make_store(gh):
    return lambda env: github_store.GitHubStore(env["GITHUB_PAT"], transport=gh)


def three_cards():
    return {"カードA.md": due_card("本A"), "カードB.md": due_card("本B"), "カードC.md": due_card("本C")}


class RunBase(unittest.TestCase):
    def call(self, gh=None, mailer=None, env=None, auth=GOOD, now=NOW):
        """run を1回呼ぶ。(status, obj, ログの行, gh, mailer) を返す。"""
        gh = gh if gh is not None else FakeGitHub(three_cards())
        mailer = mailer if mailer is not None else FakeMailer()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status, obj = cron_morning.run(auth, dict(ENV if env is None else env), now, make_store(gh), mailer)
        line = out.getvalue()
        for secret in SECRET_VALUES:
            self.assertNotIn(secret, line)
            self.assertNotIn(secret, json.dumps(obj))
        return status, obj, line, gh, mailer

    def assertOneLine(self, line, status, result):
        self.assertEqual(len(line.strip().splitlines()), 1, line)
        self.assertRegex(line, r"^cards-morning: utc=2026-12-07T21:00:05Z jst=2026-12-08T06:00:05\+09:00 "
                               r"status=%d result=%s( |$)" % (status, re.escape(result)))


class AuthTest(RunBase):
    def test_bad_secret_is_401_and_nothing_outside_is_called(self):
        for auth in (None, "", "Bearer ", "Bearer wrong", SECRET, "token " + SECRET, "bearer " + SECRET,
                     GOOD + "x", GOOD[:-1], "Bearer \xe9", "Bearer 日本語"):
            with self.subTest(auth=auth):
                status, obj, line, gh, mailer = self.call(auth=auth)
                self.assertEqual((status, obj["ok"], obj["result"]), (401, False, "unauthorized"))
                self.assertOneLine(line, 401, "unauthorized")
                self.assertEqual((gh.calls, mailer.calls), ([], []))

    def test_unset_cron_secret_rejects_everything(self):
        for secret in (None, ""):
            env = {k: v for k, v in ENV.items() if k != "CRON_SECRET"}
            if secret is not None:
                env["CRON_SECRET"] = secret
            for auth in (None, "Bearer ", "Bearer None", GOOD):
                with self.subTest(secret=secret, auth=auth):
                    status, _, _, gh, mailer = self.call(env=env, auth=auth)
                    self.assertEqual(status, 401)
                    self.assertEqual((gh.calls, mailer.calls), ([], []))

    def test_missing_github_pat_is_500_server_not_configured(self):
        env = {k: v for k, v in ENV.items() if k != "GITHUB_PAT"}
        status, obj, line, gh, mailer = self.call(env=env)
        self.assertEqual((status, obj["result"]), (500, "server_not_configured"))
        self.assertOneLine(line, 500, "server_not_configured")
        self.assertEqual((gh.calls, mailer.calls), ([], []))
        self.assertNotIn("GITHUB_PAT", line)  # どの鍵かは出さない


class DryRunTest(RunBase):
    def test_not_enabled_selects_but_writes_and_sends_nothing(self):
        for value in (None, "", "0", "true", "yes"):
            env = {k: v for k, v in ENV.items() if k != "MAIL_SEND_ENABLED"}
            if value is not None:
                env["MAIL_SEND_ENABLED"] = value
            with self.subTest(value=value):
                status, obj, line, gh, mailer = self.call(env=env)
                self.assertEqual((status, obj["result"]), (200, "dry-run"))
                self.assertOneLine(line, 200, "dry-run")
                self.assertIn("questions=2", line)
                self.assertEqual(gh.puts, [])
                self.assertEqual(mailer.calls, [])

    def test_dry_run_does_not_write_even_when_there_are_no_questions(self):
        env = {k: v for k, v in ENV.items() if k != "MAIL_SEND_ENABLED"}
        status, obj, line, gh, mailer = self.call(gh=FakeGitHub({}), env=env)
        self.assertEqual((status, obj["result"]), (200, "dry-run"))
        self.assertIn("questions=0", line)
        self.assertEqual((gh.puts, mailer.calls), ([], []))

    def test_dry_run_still_reports_already(self):
        env = {k: v for k, v in ENV.items() if k != "MAIL_SEND_ENABLED"}
        gh = FakeGitHub(three_cards())
        gh.put(PLAN, json.dumps({"notice": {"state": "sent"}}))
        status, obj, _, _, _ = self.call(gh=gh, env=env)
        self.assertEqual((status, obj["result"]), (200, "already"))


class SendTest(RunBase):
    def test_sends_once_after_claiming_and_records_sent(self):
        events = []
        gh = FakeGitHub(three_cards())
        real = gh.__call__
        mailer = FakeMailer(events=events)

        def spy(method, url, headers, body):
            if method == "PUT" and "plans" in url:
                events.append("put:" + json.loads(base64.b64decode(json.loads(body)["content"]))["notice"]["state"])
            return real(method, url, headers, body)

        # spy を transport にして呼ぶ（FakeGitHub の記録はそのまま使う）
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status, obj = cron_morning.run(GOOD, dict(ENV), NOW, lambda env: github_store.GitHubStore(
                env["GITHUB_PAT"], transport=spy), mailer)
        line = out.getvalue()
        self.assertEqual((status, obj["result"]), (200, "sent"))
        self.assertOneLine(line, 200, "sent")
        self.assertEqual(events, ["put:claimed", "mail", "put:sent"])  # 取る → 送る → 結果
        self.assertEqual(len(mailer.calls), 1)
        to, subject, body = mailer.calls[0]
        self.assertEqual(to, MAIL_TO)
        self.assertEqual(subject, "想起テスト 2026-12-08")
        self.assertIn("https://mybrain-cards.vercel.app/", body)
        plan = gh.plan()
        self.assertEqual(plan["date"], "2026-12-08")
        self.assertEqual(plan["notice"]["state"], "sent")
        self.assertEqual(len(plan["questions"]), 2)  # RECALL_LIMIT=2
        self.assertEqual({q["qtype"] for q in plan["questions"]}, {"recall"})
        self.assertEqual(len({q["book"] for q in plan["questions"]}), 2)  # 同じ本を2つ出さない
        for text in (json.dumps(plan), line):
            self.assertNotIn(MAIL_TO, text)

    def test_mail_does_not_carry_the_questions(self):
        _, _, _, gh, mailer = self.call()
        _, subject, body = mailer.calls[0]
        for q in gh.plan()["questions"]:
            self.assertNotIn(q["book"], subject + body)

    def test_creates_the_plan_without_sha_on_the_first_day(self):
        _, _, _, gh, _ = self.call()
        self.assertEqual([c for c in gh.calls if c[0] == "PUT"], [("PUT", PLAN), ("PUT", PLAN)])
        self.assertEqual(gh.plan()["notice"]["state"], "sent")

    def test_keeps_other_keys_of_an_existing_plan(self):
        gh = FakeGitHub(three_cards())
        gh.put(PLAN, json.dumps({"watchdog": {"state": "claimed"}}))
        status, obj, _, gh, mailer = self.call(gh=gh)
        self.assertEqual((status, obj["result"]), (200, "sent"))
        plan = gh.plan()
        self.assertEqual(plan["watchdog"], {"state": "claimed"})
        self.assertEqual(plan["notice"]["state"], "sent")
        self.assertEqual(len(mailer.calls), 1)

    def test_failed_yesterday_is_retried(self):
        gh = FakeGitHub(three_cards())
        gh.put(PLAN, json.dumps({"notice": {"state": "failed"}}))
        status, obj, _, gh, mailer = self.call(gh=gh)
        self.assertEqual((status, obj["result"], len(mailer.calls)), (200, "sent", 1))

    def test_missing_mail_keys_do_not_claim(self):
        for name in ("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN", "MAIL_FROM", "MAIL_TO"):
            with self.subTest(name=name):
                env = {k: v for k, v in ENV.items() if k != name}
                status, obj, line, gh, mailer = self.call(env=env)
                self.assertEqual((status, obj["result"]), (500, "server_not_configured"))
                self.assertNotIn(name, line)
                self.assertEqual((gh.puts, mailer.calls), ([], []))


class AlreadyTest(RunBase):
    def test_claimed_sent_unknown_are_not_sent_again(self):
        for state in ("claimed", "sent", "unknown"):
            with self.subTest(state=state):
                gh = FakeGitHub(three_cards())
                gh.put(PLAN, json.dumps({"date": "2026-12-08", "notice": {"state": state}}))
                status, obj, line, gh, mailer = self.call(gh=gh)
                self.assertEqual((status, obj["result"]), (200, "already"))
                self.assertOneLine(line, 200, "already")
                self.assertEqual((gh.puts, mailer.calls), ([], []))

    def test_second_call_the_same_day_is_already(self):
        gh = FakeGitHub(three_cards())
        mailer = FakeMailer()
        self.call(gh=gh, mailer=mailer)
        status, obj, _, _, _ = self.call(gh=gh, mailer=mailer)
        self.assertEqual((status, obj["result"], len(mailer.calls)), (200, "already", 1))

    def test_a_broken_plan_is_not_overwritten(self):
        for text in ("{not json", "[1, 2]"):
            with self.subTest(text=text):
                gh = FakeGitHub(three_cards())
                gh.put(PLAN, text)
                status, obj, line, gh, mailer = self.call(gh=gh)
                self.assertEqual((status, obj["result"]), (502, "failed"))
                self.assertIn("reason=plan_unreadable", line)
                self.assertEqual((gh.puts, mailer.calls), ([], []))


class NothingDueTest(RunBase):
    def test_no_cards_writes_nothing_due_and_does_not_send(self):
        status, obj, line, gh, mailer = self.call(gh=FakeGitHub({}))
        self.assertEqual((status, obj["result"]), (200, "nothing_due"))
        self.assertOneLine(line, 200, "nothing_due")
        self.assertEqual(gh.plan()["notice"]["state"], "nothing_due")
        self.assertEqual(mailer.calls, [])

    def test_cards_none_due_writes_nothing_due(self):
        future = F.make_card(claim="A", why="B", scene="- C", history="", status="安定", next_review="2999-01-01")
        status, obj, _, gh, mailer = self.call(gh=FakeGitHub({"x.md": future}))
        self.assertEqual((status, obj["result"], len(mailer.calls)), (200, "nothing_due", 0))

    def test_nothing_due_is_not_a_blocking_state(self):
        gh = FakeGitHub(three_cards())
        gh.put(PLAN, json.dumps({"notice": {"state": "nothing_due"}}))
        status, obj, _, _, mailer = self.call(gh=gh)
        self.assertEqual((status, obj["result"], len(mailer.calls)), (200, "sent", 1))


class ConflictTest(RunBase):
    def test_another_run_claims_first_so_this_one_is_already(self):
        gh = FakeGitHub(three_cards())
        gh.before_put.append(lambda: gh.put(PLAN, json.dumps({"notice": {"state": "claimed", "run_id": "other"}})))
        status, obj, _, gh, mailer = self.call(gh=gh)
        self.assertEqual((status, obj["result"]), (200, "already"))
        self.assertEqual(mailer.calls, [])
        self.assertEqual(gh.puts, [])  # 自分は何も書いていない

    def test_a_plan_created_meanwhile_gives_422_and_reads_again(self):
        gh = FakeGitHub(three_cards())  # 読んだときは無い → 新規作成（sha なし）が 422
        gh.before_put.append(lambda: gh.put(PLAN, json.dumps({"notice": {"state": "sent"}})))
        status, obj, _, _, mailer = self.call(gh=gh)
        self.assertEqual((status, obj["result"], len(mailer.calls)), (200, "already", 0))

    def test_conflict_three_times_is_failed_and_nothing_is_sent(self):
        gh = FakeGitHub(three_cards())
        # 書く直前に毎回、別の起動が（claimed ではない）計画を書き替えて sha を進める
        for _ in range(5):
            gh.before_put.append(lambda: gh.put(PLAN, json.dumps({"watchdog": {"state": "x"}})))
        status, obj, line, gh, mailer = self.call(gh=gh)
        self.assertEqual((status, obj["result"]), (502, "failed"))
        self.assertIn("reason=conflict", line)
        self.assertEqual(mailer.calls, [])
        self.assertEqual(sum(1 for c in gh.calls if c == ("PUT", PLAN)), 3)

    def test_selection_is_not_repeated_on_retry(self):
        gh = FakeGitHub(three_cards())
        gh.before_put.append(lambda: gh.put(PLAN, json.dumps({"watchdog": {"state": "x"}})))
        status, obj, _, gh, mailer = self.call(gh=gh)
        self.assertEqual((status, obj["result"], len(mailer.calls)), (200, "sent", 1))
        self.assertEqual(sum(1 for c in gh.calls if c == ("GET", "trees")), 1)

    def test_conflict_while_recording_the_result_rewrites_only_the_notice(self):
        gh = FakeGitHub(three_cards())
        mailer = FakeMailer()
        mailer_call = mailer.__call__

        def mail_then_interleave(to, subject, body):
            gh.put(PLAN, json.dumps({"watchdog": {"state": "x"}, "notice": {"state": "claimed"}}))  # 送っている間に割り込み
            return mailer_call(to, subject, body)

        status, obj, _, gh, _ = self.call(gh=gh, mailer=mail_then_interleave)
        self.assertEqual((status, obj["result"]), (200, "sent"))
        self.assertEqual(gh.plan()["notice"]["state"], "sent")
        self.assertEqual(gh.plan()["watchdog"], {"state": "x"})
        self.assertEqual(len(mailer.calls), 1)  # 送り直さない


class SendFailureTest(RunBase):
    def test_send_unknown_records_unknown_and_does_not_retry(self):
        mailer = FakeMailer(error=gmail_sender.SendUnknown("送信が途中で終わった（TimeoutError）。届いたかは不明"))
        status, obj, line, gh, mailer = self.call(mailer=mailer)
        self.assertEqual((status, obj["result"]), (502, "unknown"))
        self.assertOneLine(line, 502, "unknown")
        self.assertIn("reason=SendUnknown", line)
        self.assertEqual(gh.plan()["notice"]["state"], "unknown")
        self.assertEqual(len(mailer.calls), 1)
        # 次の回は送らない
        status2, obj2, _, _, mailer2 = self.call(gh=gh)
        self.assertEqual((status2, obj2["result"], mailer2.calls), (200, "already", []))

    def test_gmail_error_records_failed_with_the_http_status(self):
        mailer = FakeMailer(error=gmail_sender.GmailError("送信が 403"))
        status, obj, line, gh, _ = self.call(mailer=mailer)
        self.assertEqual((status, obj["result"]), (502, "failed"))
        self.assertIn("upstream=gmail:403", line)
        self.assertIn("reason=GmailError", line)
        self.assertEqual(gh.plan()["notice"]["state"], "failed")

    def test_token_error_shows_the_http_status(self):
        mailer = FakeMailer(error=gmail_sender.GmailError("token の取得が 401"))
        _, _, line, _, _ = self.call(mailer=mailer)
        self.assertIn("upstream=gmail:401", line)

    def test_unexpected_error_is_failed_with_only_the_type_name(self):
        mailer = FakeMailer(error=KeyError("fake-refresh-token"))
        status, obj, line, gh, _ = self.call(mailer=mailer)
        self.assertEqual((status, obj["result"]), (500, "failed"))
        self.assertIn("reason=KeyError", line)
        self.assertEqual(gh.plan()["notice"]["state"], "failed")

    def test_if_the_result_cannot_be_written_the_notice_stays_claimed(self):
        gh = FakeGitHub(three_cards())
        first = {"n": 0}
        real = gh.__call__

        def flaky(method, url, headers, body):
            if method == "PUT" and "plans" in url:
                first["n"] += 1
                if first["n"] >= 2:  # 2回目（結果）以降の書き込みが落ちる
                    return 500, b"{}"
            return real(method, url, headers, body)

        mailer = FakeMailer()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status, obj = cron_morning.run(GOOD, dict(ENV), NOW, lambda env: github_store.GitHubStore(
                env["GITHUB_PAT"], transport=flaky), mailer)
        self.assertEqual((status, obj["result"]), (200, "sent"))
        self.assertIn("notice_saved=0", out.getvalue())
        self.assertEqual(gh.plan()["notice"]["state"], "claimed")  # 次の回は already になり、二重に送らない
        self.assertEqual(len(mailer.calls), 1)


class UpstreamLogTest(RunBase):
    def test_github_errors_show_the_http_status_and_the_error_kind(self):
        for code in (401, 403, 404, 422, 500, 502):
            for key in (("GET", "plans/"), ("GET", "trees"), ("GET", "カードA.md")):
                with self.subTest(code=code, key=key):
                    gh = FakeGitHub(three_cards())
                    gh.fail[key] = code
                    status, obj, line, gh, mailer = self.call(gh=gh)
                    if key == ("GET", "plans/") and code == 404:
                        continue  # 404 は「まだ無い」。ここでは通常の道
                    if key == ("GET", "カードA.md") and code == 404:
                        continue
                    self.assertEqual((status, obj["result"]), (502, "failed"))
                    self.assertIn("upstream=github:%d" % code, line)
                    self.assertIn("reason=StoreError", line)
                    self.assertEqual(mailer.calls, [])

    def test_claim_write_failure_sends_nothing(self):
        gh = FakeGitHub(three_cards())
        gh.fail[("PUT", "plans/")] = 403
        status, obj, line, gh, mailer = self.call(gh=gh)
        self.assertEqual((status, obj["result"]), (502, "failed"))
        self.assertIn("upstream=github:403", line)
        self.assertEqual(mailer.calls, [])

    def test_unexpected_exception_is_internal_error_with_the_type_only(self):
        def boom(env):
            raise RuntimeError("fake-github-pat-9876543210")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status, obj = cron_morning.run(GOOD, dict(ENV), NOW, boom, FakeMailer())
        self.assertEqual((status, obj["result"]), (500, "internal_error"))
        self.assertIn("reason=RuntimeError", out.getvalue())
        self.assertNotIn(PAT, out.getvalue())
        self.assertNotIn(PAT, json.dumps(obj))


class SelectionTest(RunBase):
    def test_reads_cards_from_the_store_and_never_from_the_folder(self):
        gh = FakeGitHub({**three_cards(), "README.txt": "x", ".hidden.md": due_card("本H"),
                         "メモ.md": "# ただのメモ\n"})
        gh.put("docs/今日.md", due_card("本D"))  # フォルダの中は読まない
        _, _, _, gh, _ = self.call(gh=gh)
        read = {c[1] for c in gh.calls if c[0] == "GET" and c[1].endswith(".md")}
        self.assertEqual(read, {"カードA.md", "カードB.md", "カードC.md", "メモ.md"})
        self.assertIn(("GET", "recent_books.json"), gh.calls)

    def test_recall_limit_sets_the_number_of_questions(self):
        for value, expected in (("1", 1), ("3", 3), ("", 1), ("abc", 1), ("0", 1), ("-2", 1), ("9", 3)):
            with self.subTest(value=value):
                env = dict(ENV, RECALL_LIMIT=value)
                _, _, _, gh, _ = self.call(env=env)
                self.assertEqual(len(gh.plan()["questions"]), expected)  # 本が3冊なので最大3

    def test_unset_recall_limit_defaults_to_one_like_the_github_path(self):
        env = {k: v for k, v in ENV.items() if k != "RECALL_LIMIT"}
        _, _, _, gh, _ = self.call(env=env)
        self.assertEqual(len(gh.plan()["questions"]), 1)

    def test_recent_books_from_the_store_are_used(self):
        today = cron_morning.card_lib.today_jst().isoformat()
        recent = json.dumps({"updated": today, "windows": {"365": ["本C"], "183": ["本C"]}}, ensure_ascii=False)
        gh = FakeGitHub(three_cards())
        gh.put("recent_books.json", recent)
        with mock.patch.dict(os.environ, {"RECALL_RECENT_WINDOW": "365"}):
            _, _, _, gh, _ = self.call(gh=gh, env=dict(ENV, RECALL_LIMIT="1"))
        self.assertEqual([q["book"] for q in gh.plan()["questions"]], ["本C"])

    def test_without_recent_books_in_the_store_the_local_file_is_not_read(self):
        with mock.patch.dict(os.environ, {"RECALL_RECENT_WINDOW": "365"}), \
                mock.patch("builtins.open", side_effect=AssertionError("ローカルのファイルを読んだ")):
            status, obj, _, gh, _ = self.call(env=dict(ENV, RECALL_LIMIT="1"))
        self.assertEqual((status, obj["result"]), (200, "sent"))


class FakeSocket:
    def __init__(self, raw):
        self.raw = raw
        self.sent = b""

    def makefile(self, *args, **kwargs):
        return io.BytesIO(self.raw)

    def sendall(self, data):
        self.sent += bytes(data)


class HandlerTest(unittest.TestCase):
    def request(self, method="GET", auth=None, gh=None, mailer=None):
        gh = gh if gh is not None else FakeGitHub(three_cards())
        mailer = mailer if mailer is not None else FakeMailer()

        class H(cron_morning.handler):
            env = dict(ENV)
            store_factory = staticmethod(make_store(gh))
            clock = staticmethod(lambda: NOW)

        H.mailer = mailer
        lines = ["%s /api/cron_morning HTTP/1.1" % method, "Host: example.invalid"]
        if auth is not None:
            lines.append("Authorization: %s" % auth)
        sock = FakeSocket(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            H(sock, ("127.0.0.1", 0), None)
        head, _, body = sock.sent.partition(b"\r\n\r\n")
        return int(head.split()[1]), head.decode("latin-1"), body, out.getvalue(), gh, mailer

    def test_get_with_the_right_secret_sends(self):
        status, head, body, log, gh, mailer = self.request("GET", GOOD)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["result"], "sent")
        self.assertIn("Cache-Control: no-store", head)
        self.assertEqual(len(mailer.calls), 1)
        self.assertEqual(len(log.strip().splitlines()), 1)

    def test_get_without_the_secret_is_401(self):
        for auth in (None, "Bearer wrong", "Bearer \xe9"):  # latin-1 の1文字も落ちない
            with self.subTest(auth=auth):
                status, _, body, log, gh, mailer = self.request("GET", auth)
                self.assertEqual(status, 401)
                self.assertEqual(json.loads(body)["result"], "unauthorized")
                self.assertEqual((gh.calls, mailer.calls), ([], []))
                self.assertIn("status=401 result=unauthorized", log)

    def test_other_methods_are_405_and_do_nothing(self):
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"):
            with self.subTest(method=method):
                status, head, body, log, gh, mailer = self.request(method, GOOD)  # 秘密が合っていても動かさない
                self.assertEqual(status, 405)
                self.assertIn("Allow: GET", head)
                if method == "HEAD":
                    self.assertEqual(body, b"")
                else:
                    self.assertEqual(json.loads(body)["error"], "method_not_allowed")
                self.assertEqual((gh.calls, gh.puts, mailer.calls), ([], [], []))

    def test_old_workflow_dispatch_is_gone(self):
        for name in ("dispatch_workflow", "run_started_today", "DISPATCH_URL", "WORKFLOW"):
            self.assertFalse(hasattr(cron_morning, name), name)


if __name__ == "__main__":
    unittest.main()
