"""api/watchdog.py の試験（設計書_cards.md §4・§6）。ネットワークには出ない。

保存先は Contents API の sha の決まりを真似たメモリ上の偽物（FakeStore）、Gmail は偽物の send、
通しの1本だけ GitHubStore と gmail_sender の本物に、偽の transport / opener を付けて確かめる。
鍵・宛先は作り物の文字列。

実行：cd 90.mybrain/cards && python3 -m unittest tests/test_api_watchdog.py -v
"""
import base64
import contextlib
import importlib.util
import io
import json
import os
import re
import sys
import unittest
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import github_store as gst  # noqa: E402
import gmail_sender  # noqa: E402

# `watchdog` という名前は scripts/watchdog.py（旧の Issue の見張り。tests/test_watchdog.py）と同じ。
# 同じプロセスで全部の試験を回しても取り違えないよう、別の名前で api/watchdog.py を読む。
_spec = importlib.util.spec_from_file_location("cards_api_watchdog", os.path.join(HERE, "..", "api", "watchdog.py"))
watchdog = importlib.util.module_from_spec(_spec)
sys.modules["cards_api_watchdog"] = watchdog
_spec.loader.exec_module(watchdog)

SECRET = "fake-cron-secret-wd-0123456789"
PAT = "fake-github-pat-wd"
MAIL_TO = "fake-to@example.invalid"
ENV = {
    "CRON_SECRET": SECRET,
    "MAIL_SEND_ENABLED": "1",
    "GITHUB_PAT": PAT,
    "GMAIL_CLIENT_ID": "fake-client-id",
    "GMAIL_CLIENT_SECRET": "fake-client-secret",
    "GMAIL_REFRESH_TOKEN": "fake-refresh-token",
    "MAIL_FROM": "fake-from@example.invalid",
    "MAIL_TO": MAIL_TO,
}
SECRET_VALUES = [v for k, v in ENV.items() if k != "MAIL_SEND_ENABLED"]
GOOD = "Bearer %s" % SECRET
NOW = datetime(2026, 12, 7, 2, 0, 7, tzinfo=timezone.utc)  # JST は 2026-12-07 11:00:07
DAY = "2026-12-07"
PATH = "plans/%s.json" % DAY

LINE_RE = re.compile(
    r"^cards-watchdog: utc=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ jst=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+09:00"
    r" status=\d+ result=[A-Za-z0-9_.-]+( [a-z0-9_]+=[^\s=]+)*$")


class FakeStore:
    """Contents API の sha の決まりを真似る：sha 付きは今の sha と同じときだけ通り、sha なしは無いときだけ作れる。"""

    def __init__(self, files=None, events=None):
        self.files = {p: (json.dumps(o, ensure_ascii=False), "sha0") for p, o in (files or {}).items()}
        self.counter = 0
        self.events = events if events is not None else []
        self.writes = []  # (path, obj, sha)
        self.reads = 0
        self.before_write = None  # 書く直前に呼ぶ（別の回の書き込みを真似る）
        self.read_error = None
        self.write_error = None  # {回数（1始まり）: 例外}

    def put_external(self, path, obj):
        self.counter += 1
        self.files[path] = (json.dumps(obj, ensure_ascii=False), "ext%d" % self.counter)

    def read_json(self, path):
        self.reads += 1
        self.events.append("read")
        if self.read_error:
            raise self.read_error
        if path not in self.files:
            return None, None
        text, sha = self.files[path]
        return json.loads(text), sha

    def write_json(self, path, obj, sha, message):
        self.events.append("write")
        n = len(self.writes) + 1
        if self.before_write:
            self.before_write(self, n)
        if self.write_error and n in self.write_error:
            raise self.write_error[n]
        self.writes.append((path, json.loads(json.dumps(obj)), sha))
        current = self.files.get(path)
        if sha is None and current is not None:
            raise gst.ConflictError("exists", 422, "exists")
        if sha is not None and (current is None or current[1] != sha):
            raise gst.ConflictError("stale", 409, "stale")
        self.counter += 1
        new_sha = "s%d" % self.counter
        self.files[path] = (json.dumps(obj, ensure_ascii=False), new_sha)
        return new_sha

    def plan(self, path=PATH):
        return json.loads(self.files[path][0]) if path in self.files else None


class FakeSend:
    def __init__(self, events=None, error=None):
        self.calls = []
        self.events = events if events is not None else []
        self.error = error

    def __call__(self, to, subject, body, env=None, **kw):
        self.events.append("send")
        self.calls.append((to, subject, body))
        if self.error:
            raise self.error
        return "id-1"


def call(authorization=GOOD, env=ENV, now=NOW, store=None, send=None):
    """run を呼び、(status, obj, 出た標準出力) を返す。"""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        status, obj = watchdog.run(authorization, env, now=now, store=store, send=send or FakeSend())
    return status, obj, out.getvalue()


def lines(text):
    return text.splitlines()


class UnusedStore:
    """触ったら失敗する：認証・dry-run・設定の欠けでは、保存先を読まない。"""

    def __getattr__(self, name):
        raise AssertionError("store.%s を呼んではいけない" % name)


class AuthTest(unittest.TestCase):
    def test_missing_or_wrong_secret_is_401_without_touching_anything(self):
        for auth in (None, "", "Bearer ", "Bearer wrong", SECRET, "token %s" % SECRET, "bearer %s" % SECRET,
                     GOOD + "x", GOOD[:-1], "Bearer \xe9", "Bearer 秘密"):
            with self.subTest(auth=auth):
                send = FakeSend()
                status, obj, out = call(auth, store=UnusedStore(), send=send)
                self.assertEqual((status, obj["ok"], obj["error"]), (401, False, "unauthorized"))
                self.assertEqual(send.calls, [])
                self.assertEqual(len(lines(out)), 1)
                self.assertIn("status=401 result=unauthorized", out)

    def test_unset_cron_secret_rejects_everything(self):
        for secret in (None, ""):
            env = {k: v for k, v in ENV.items() if k != "CRON_SECRET"}
            if secret is not None:
                env["CRON_SECRET"] = secret
            for auth in (None, "Bearer ", "Bearer None", GOOD, "Bearer %s" % secret):
                with self.subTest(secret=secret, auth=auth):
                    status, _, _ = call(auth, env=env, store=UnusedStore())
                    self.assertEqual(status, 401)

    def test_latin1_header_with_non_latin_secret_does_not_raise(self):
        env = dict(ENV, CRON_SECRET="秘密の鍵")
        status, _, _ = call("Bearer 秘密の鍵", env=env, store=UnusedStore())
        self.assertEqual(status, 401)  # latin-1 に戻せない文字は合わない扱い。落ちない


class SwitchTest(unittest.TestCase):
    def test_dry_run_does_nothing_unless_enabled_is_exactly_1(self):
        for value in (None, "", "0", "true", "yes", "11", " 1"):
            with self.subTest(value=value):
                env = {k: v for k, v in ENV.items() if k != "MAIL_SEND_ENABLED"}
                if value is not None:
                    env["MAIL_SEND_ENABLED"] = value
                send = FakeSend()
                status, obj, out = call(env=env, store=UnusedStore(), send=send)
                self.assertEqual((status, obj), (200, {"ok": True, "result": "dry-run"}))
                self.assertEqual(send.calls, [])
                self.assertEqual(len(lines(out)), 1)
                self.assertIn("status=200 result=dry-run", out)

    def test_dry_run_comes_before_the_configuration_check(self):
        status, obj, _ = call(env={"CRON_SECRET": SECRET}, store=UnusedStore())
        self.assertEqual((status, obj["result"]), (200, "dry-run"))

    def test_missing_key_is_server_not_configured_and_does_not_name_it(self):
        for name in watchdog.REQUIRED_ENV:
            with self.subTest(missing=name):
                env = {k: v for k, v in ENV.items() if k != name}
                send = FakeSend()
                status, obj, out = call(env=env, store=UnusedStore(), send=send)
                self.assertEqual((status, obj["result"], obj["error"]), (500, "server_not_configured", "server_not_configured"))
                self.assertEqual(send.calls, [])
                self.assertNotIn(name, out)
                self.assertNotIn(name, json.dumps(obj))
                self.assertIn("status=500 result=server_not_configured", out)

    def test_empty_key_counts_as_missing(self):
        status, obj, _ = call(env=dict(ENV, MAIL_TO=""), store=UnusedStore())
        self.assertEqual((status, obj["result"]), (500, "server_not_configured"))


class NoticeStateTest(unittest.TestCase):
    def test_sent_and_nothing_due_mean_ok_with_no_write_and_no_mail(self):
        for state in ("sent", "nothing_due"):
            with self.subTest(state=state):
                store = FakeStore({PATH: {"notice": {"state": state}}})
                send = FakeSend()
                status, obj, out = call(store=store, send=send)
                self.assertEqual((status, obj), (200, {"ok": True, "result": "ok"}))
                self.assertEqual(store.writes, [])
                self.assertEqual(send.calls, [])
                self.assertIn("status=200 result=ok notice=%s" % state, out)

    def test_not_sent_states_alert(self):
        cases = {"claimed": {"state": "claimed"}, "unknown": {"state": "unknown"}, "failed": {"state": "failed"},
                 "none-no-notice": None, "none-empty-notice": {}, "none-bad-notice": "oops"}
        for name, notice in cases.items():
            with self.subTest(case=name):
                plan = {"date": DAY, "questions": ["Q-secret-content"]}
                if notice is not None:
                    plan["notice"] = notice
                store = FakeStore({PATH: plan})
                send = FakeSend()
                status, obj, out = call(store=store, send=send)
                self.assertEqual((status, obj), (200, {"ok": True, "result": "alerted"}))
                self.assertEqual(len(send.calls), 1)
                self.assertEqual(send.calls[0][0], MAIL_TO)
                self.assertIn("result=alerted", out)
                # 朝の計画の中身（date・questions・notice）を壊さずに watchdog だけ足す
                final = store.plan()
                self.assertEqual(final["questions"], ["Q-secret-content"])
                self.assertEqual(final["date"], DAY)
                self.assertEqual(final.get("notice"), notice)
                self.assertEqual(final["watchdog"]["state"], "sent")

    def test_missing_plan_alerts_and_creates_the_plan_with_watchdog_only(self):
        store = FakeStore()
        send = FakeSend()
        status, obj, out = call(store=store, send=send)
        self.assertEqual((status, obj["result"]), (200, "alerted"))
        self.assertEqual(len(send.calls), 1)
        self.assertEqual(store.writes[0][2], None)  # 初めての日は sha なしで作る
        self.assertEqual(set(store.plan()), {"watchdog"})
        self.assertEqual(store.plan()["watchdog"]["state"], "sent")
        self.assertIn("notice=none", out)

    def test_path_uses_the_jst_date(self):
        # 2026-12-06 15:30 UTC は JST では 12-07 00:30
        store = FakeStore({"plans/2026-12-07.json": {"notice": {"state": "sent"}}})
        status, obj, _ = call(now=datetime(2026, 12, 6, 15, 30, tzinfo=timezone.utc), store=store)
        self.assertEqual(obj["result"], "ok")
        # 2026-12-06 14:59 UTC は JST では 12-06 23:59
        store = FakeStore({"plans/2026-12-06.json": {"notice": {"state": "sent"}}})
        status, obj, _ = call(now=datetime(2026, 12, 6, 14, 59, tzinfo=timezone.utc), store=store)
        self.assertEqual(obj["result"], "ok")


class ClaimedMarkTest(unittest.TestCase):
    def test_claimed_is_written_before_the_mail_and_the_result_after(self):
        events = []
        store = FakeStore(events=events)
        send = FakeSend(events=events)
        call(store=store, send=send)
        self.assertEqual(events, ["read", "write", "send", "write"])
        self.assertEqual(store.writes[0][1]["watchdog"]["state"], "claimed")
        self.assertEqual(store.writes[1][1]["watchdog"]["state"], "sent")

    def test_result_write_uses_the_sha_returned_by_the_claimed_write(self):
        store = FakeStore({PATH: {"notice": {"state": "failed"}}})
        call(store=store)
        self.assertEqual(store.writes[0][2], "sha0")  # 読んだときの sha
        self.assertEqual(store.writes[1][2], "s1")  # claimed を書いた応答の sha

    def test_already_when_watchdog_is_claimed_sent_or_unknown(self):
        for state in ("claimed", "sent", "unknown"):
            with self.subTest(state=state):
                store = FakeStore({PATH: {"watchdog": {"state": state}}})
                send = FakeSend()
                status, obj, out = call(store=store, send=send)
                self.assertEqual((status, obj), (200, {"ok": True, "result": "already"}))
                self.assertEqual(send.calls, [])
                self.assertEqual(store.writes, [])
                self.assertIn("result=already", out)
                self.assertIn("watchdog=%s" % state, out)

    def test_failed_watchdog_is_tried_again_by_the_next_call(self):
        store = FakeStore({PATH: {"watchdog": {"state": "failed"}}})
        send = FakeSend()
        status, obj, _ = call(store=store, send=send)
        self.assertEqual(obj["result"], "alerted")
        self.assertEqual(len(send.calls), 1)

    def test_second_call_the_same_day_does_not_send_again(self):
        store = FakeStore()
        send = FakeSend()
        call(store=store, send=send)
        status, obj, _ = call(store=store, send=send)
        self.assertEqual(obj["result"], "already")
        self.assertEqual(len(send.calls), 1)

    def test_a_non_conflict_error_on_claim_sends_nothing(self):
        store = FakeStore()
        store.write_error = {1: gst.StoreError("書けない（403）：x", status=403)}
        send = FakeSend()
        status, obj, out = call(store=store, send=send)
        self.assertEqual((status, obj["result"], obj["error"]), (502, "internal_error", "store_error"))
        self.assertEqual(send.calls, [])
        self.assertIn("status=502 result=internal_error reason=StoreError github_status=403", out)


class ConflictTest(unittest.TestCase):
    def test_conflict_then_rival_already_sent_means_ok_and_no_mail(self):
        store = FakeStore({PATH: {"notice": {"state": "failed"}}})

        def rival(s, n):
            if n == 1:
                s.put_external(PATH, {"notice": {"state": "sent"}})

        store.before_write = rival
        send = FakeSend()
        status, obj, _ = call(store=store, send=send)
        self.assertEqual((status, obj["result"]), (200, "ok"))
        self.assertEqual(send.calls, [])

    def test_conflict_then_rival_claimed_means_already_and_no_mail(self):
        store = FakeStore()  # 計画なし → sha なしで作ろうとして、先に別の回が作った（422 exists）

        def rival(s, n):
            if n == 1:
                s.put_external(PATH, {"watchdog": {"state": "claimed"}})

        store.before_write = rival
        send = FakeSend()
        status, obj, _ = call(store=store, send=send)
        self.assertEqual((status, obj["result"]), (200, "already"))
        self.assertEqual(send.calls, [])

    def test_conflict_once_then_retries_from_the_read_and_sends_once(self):
        store = FakeStore({PATH: {"notice": {"state": "failed"}}})

        def bump(s, n):
            if n == 1:
                s.put_external(PATH, {"notice": {"state": "failed"}, "extra": 1})  # sha だけ変わる

        store.before_write = bump
        send = FakeSend()
        status, obj, _ = call(store=store, send=send)
        self.assertEqual((status, obj["result"]), (200, "alerted"))
        self.assertEqual(len(send.calls), 1)
        self.assertEqual(store.plan()["extra"], 1)  # 読み直した版の上に書いた（相手の変更を消さない）

    def test_three_conflicts_is_alert_failed_and_sends_nothing(self):
        store = FakeStore({PATH: {"notice": {"state": "failed"}}})
        store.before_write = lambda s, n: s.put_external(PATH, {"notice": {"state": "failed"}, "n": n})
        send = FakeSend()
        status, obj, out = call(store=store, send=send)
        self.assertEqual((status, obj["result"], obj["error"]), (409, "alert_failed", "conflict"))
        self.assertEqual(send.calls, [])
        self.assertEqual(len(store.writes), 3)
        self.assertIn("status=409 result=alert_failed reason=conflict", out)

    def test_result_conflict_rereads_and_writes_only_the_result_without_resending(self):
        store = FakeStore({PATH: {"notice": {"state": "failed"}}})

        def rival(s, n):
            if n == 2:  # 結果の書き込みの直前に、別の回が計画を変えた
                s.put_external(PATH, {"notice": {"state": "failed"}, "watchdog": {"state": "claimed"}, "late": True})

        store.before_write = rival
        send = FakeSend()
        status, obj, out = call(store=store, send=send)
        self.assertEqual((status, obj["result"]), (200, "alerted"))
        self.assertEqual(len(send.calls), 1)  # 送り直さない
        final = store.plan()
        self.assertEqual(final["watchdog"]["state"], "sent")
        self.assertTrue(final["late"])
        self.assertNotIn("state_write", out)

    def test_result_write_that_keeps_failing_still_reports_the_mail_result(self):
        store = FakeStore({PATH: {"notice": {"state": "failed"}}})
        store.before_write = lambda s, n: s.put_external(PATH, {"notice": {"state": "failed"}}) if n >= 2 else None
        send = FakeSend()
        status, obj, out = call(store=store, send=send)
        self.assertEqual((status, obj["result"]), (200, "alerted"))
        self.assertEqual(len(send.calls), 1)
        self.assertIn("state_write=conflict", out)

    def test_result_write_store_error_is_logged_with_its_http_number(self):
        store = FakeStore({PATH: {"notice": {"state": "failed"}}})
        store.write_error = {2: gst.StoreError("書けない（500）：x", status=500)}
        status, obj, out = call(store=store)
        self.assertEqual((status, obj["result"]), (200, "alerted"))
        self.assertIn("state_write=write_500", out)


class SendOutcomeTest(unittest.TestCase):
    def test_send_unknown_is_recorded_unknown_and_not_retried(self):
        store = FakeStore()
        send = FakeSend(error=gmail_sender.SendUnknown("送信が途中で終わった（TimeoutError）。届いたかは不明"))
        status, obj, out = call(store=store, send=send)
        self.assertEqual((status, obj["result"], obj["error"]), (502, "alert_failed", "send_unknown"))
        self.assertEqual(len(send.calls), 1)
        self.assertEqual(store.plan()["watchdog"]["state"], "unknown")
        self.assertIn("reason=SendUnknown", out)
        self.assertIn("watchdog=unknown", out)
        # 次の回は unknown を見て送らない
        status, obj, _ = call(store=store, send=send)
        self.assertEqual(obj["result"], "already")
        self.assertEqual(len(send.calls), 1)

    def test_gmail_error_is_failed_with_http_number_and_where(self):
        for message, number, where in (("送信が 403", "403", "send"), ("token の取得が 401", "401", "token"),
                                       ("送信が 500", "500", "send")):
            with self.subTest(message=message):
                store = FakeStore()
                send = FakeSend(error=gmail_sender.GmailError(message))
                status, obj, out = call(store=store, send=send)
                self.assertEqual((status, obj["result"], obj["error"]), (502, "alert_failed", "send_failed"))
                self.assertEqual(store.plan()["watchdog"]["state"], "failed")
                self.assertIn("reason=GmailError gmail_status=%s where=%s" % (number, where), out)
                self.assertEqual(len(lines(out)), 1)

    def test_gmail_error_without_a_number_still_logs_the_type(self):
        send = FakeSend(error=gmail_sender.GmailError("token の応答が読めない"))
        _, _, out = call(store=FakeStore(), send=send)
        self.assertIn("reason=GmailError where=token", out)
        self.assertNotIn("gmail_status", out)

    def test_failed_alert_can_be_tried_again_by_a_later_call(self):
        store = FakeStore()
        call(store=store, send=FakeSend(error=gmail_sender.GmailError("送信が 500")))
        send = FakeSend()
        status, obj, _ = call(store=store, send=send)
        self.assertEqual(obj["result"], "alerted")
        self.assertEqual(len(send.calls), 1)

    def test_unexpected_exception_is_unknown_and_logs_only_the_type_name(self):
        store = FakeStore()
        send = FakeSend(error=RuntimeError("secret-detail-%s" % PAT))
        status, obj, out = call(store=store, send=send)
        self.assertEqual((status, obj["result"], obj["error"]), (500, "internal_error", "internal_error"))
        self.assertEqual(store.plan()["watchdog"]["state"], "unknown")
        self.assertIn("reason=RuntimeError", out)
        self.assertNotIn("secret-detail", out)


class ReadFailureTest(unittest.TestCase):
    def test_store_read_error_logs_http_number_and_type_and_sends_nothing(self):
        store = FakeStore()
        store.read_error = gst.StoreError("読めない（403）：plans", status=403)
        send = FakeSend()
        status, obj, out = call(store=store, send=send)
        self.assertEqual((status, obj["result"], obj["error"]), (502, "internal_error", "store_error"))
        self.assertEqual(send.calls, [])
        self.assertEqual(store.writes, [])
        self.assertIn("reason=StoreError github_status=403", out)

    def test_network_failure_has_no_http_number_but_a_type(self):
        store = FakeStore()
        store.read_error = gst.StoreError("通信に失敗", status=None)
        _, _, out = call(store=store)
        self.assertIn("result=internal_error reason=StoreError", out)
        self.assertNotIn("github_status", out)

    def test_broken_json_is_internal_error_and_never_overwritten(self):
        store = FakeStore()
        store.files[PATH] = ("{not json", "sha0")
        send = FakeSend()
        status, obj, out = call(store=store, send=send)
        self.assertEqual((status, obj["result"]), (500, "internal_error"))
        self.assertEqual(store.writes, [])
        self.assertEqual(send.calls, [])
        self.assertIn("reason=JSONDecodeError", out)

    def test_plan_that_is_not_an_object_is_never_overwritten(self):
        store = FakeStore()
        store.files[PATH] = ("[1, 2]", "sha0")
        send = FakeSend()
        status, obj, out = call(store=store, send=send)
        self.assertEqual((status, obj["result"]), (500, "internal_error"))
        self.assertEqual((store.writes, send.calls), ([], []))
        self.assertIn("reason=PlanNotObject", out)


class MailContentTest(unittest.TestCase):
    def test_subject_has_the_date_and_body_only_date_and_state(self):
        store = FakeStore({PATH: {"notice": {"state": "failed"}, "questions": ["Q-secret-content"],
                                  "to": "someone@example.invalid"}})
        send = FakeSend()
        call(store=store, send=send)
        to, subject, body = send.calls[0]
        self.assertEqual(to, MAIL_TO)
        self.assertIn(DAY, subject)
        self.assertEqual(body, "日付：%s\nstate：failed\n" % DAY)
        for text in (subject, body):
            self.assertNotIn("Q-secret-content", text)
            self.assertNotIn("someone@example.invalid", text)

    def test_state_names_outside_the_known_set_become_other(self):
        for raw, shown in (("evil\nBcc: x@example.invalid", "other"), ("SENT", "other"), (None, "none")):
            with self.subTest(raw=raw):
                plan = {} if raw is None else {"notice": {"state": raw}}
                store = FakeStore({PATH: plan})
                send = FakeSend()
                _, _, out = call(store=store, send=send)
                self.assertEqual(send.calls[0][2], "日付：%s\nstate：%s\n" % (DAY, shown))
                self.assertIn("notice=%s" % shown, out)
                self.assertEqual(len(lines(out)), 1)

    def test_state_that_is_not_a_string_becomes_other_or_none(self):
        store = FakeStore({PATH: {"notice": {"state": ["sent"]}}})
        send = FakeSend()
        call(store=store, send=send)
        self.assertEqual(send.calls[0][2], "日付：%s\nstate：none\n" % DAY)  # 文字でなければ印なしと同じ


class LogTest(unittest.TestCase):
    def test_every_path_prints_exactly_one_well_formed_line_without_secrets(self):
        cases = [
            lambda: call(None, store=UnusedStore()),
            lambda: call(env={k: v for k, v in ENV.items() if k != "MAIL_SEND_ENABLED"}, store=UnusedStore()),
            lambda: call(env={k: v for k, v in ENV.items() if k != "MAIL_TO"}, store=UnusedStore()),
            lambda: call(store=FakeStore({PATH: {"notice": {"state": "sent"}}})),
            lambda: call(store=FakeStore()),
            lambda: call(store=FakeStore({PATH: {"watchdog": {"state": "claimed"}}})),
            lambda: call(store=FakeStore(), send=FakeSend(error=gmail_sender.SendUnknown("送信が途中で終わった"))),
            lambda: call(store=FakeStore(), send=FakeSend(error=gmail_sender.GmailError("送信が 403"))),
        ]
        results = []
        for make in cases:
            status, obj, out = make()
            self.assertEqual(len(lines(out)), 1, out)
            self.assertRegex(out.strip(), LINE_RE)
            self.assertIn("status=%d " % status, out)
            for value in SECRET_VALUES:
                self.assertNotIn(value, out)
                self.assertNotIn(value, json.dumps(obj))
            results.append(re.search(r"result=(\S+)", out).group(1))
        self.assertEqual(results, ["unauthorized", "dry-run", "server_not_configured", "ok", "alerted", "already",
                                   "alert_failed", "alert_failed"])

    def test_result_names_are_the_designed_ones(self):
        designed = set("unauthorized dry-run ok alerted alert_failed already server_not_configured internal_error".split())
        seen = set()
        for make in (lambda: call(None, store=UnusedStore()),
                     lambda: call(env={"CRON_SECRET": SECRET}, store=UnusedStore()),
                     lambda: call(store=FakeStore({PATH: {"notice": {"state": "sent"}}})),
                     lambda: call(store=FakeStore()),
                     lambda: call(store=FakeStore({PATH: {"watchdog": {"state": "sent"}}})),
                     lambda: call(store=FakeStore(), send=FakeSend(error=gmail_sender.GmailError("x"))),
                     lambda: call(env={k: v for k, v in ENV.items() if k != "GITHUB_PAT"}, store=UnusedStore()),
                     lambda: call(store=self._broken())):
            seen.add(re.search(r"result=(\S+)", make()[2]).group(1))
        self.assertEqual(seen, designed)

    @staticmethod
    def _broken():
        store = FakeStore()
        store.files[PATH] = ("{", "sha0")
        return store


class EndToEndTest(unittest.TestCase):
    """GitHubStore と gmail_sender の本物に、偽の transport / opener を付けて通す。"""

    def test_missing_plan_creates_it_via_contents_api_and_mails_once(self):
        calls = []
        shas = iter(["created1", "final2"])

        def transport(method, url, headers, body):
            calls.append((method, url, json.loads(body) if body else None))
            if method == "GET":
                return 404, b"{}"
            return 201, json.dumps({"content": {"sha": next(shas)}}).encode()

        sent = []

        class Res:
            def __init__(self, status, data):
                self.status, self._d = status, data

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return self._d

        def opener(req, timeout=None):
            sent.append(req)
            if "oauth2.googleapis.com" in req.full_url:
                return Res(200, json.dumps({"access_token": "fake-access"}).encode())
            return Res(200, json.dumps({"id": "m1"}).encode())

        store = gst.GitHubStore(PAT, transport=transport)
        send = lambda to, subject, body, env=None: gmail_sender.send_mail(to, subject, body, env=env, opener=opener)  # noqa: E731
        status, obj, out = call(store=store, send=send)
        self.assertEqual((status, obj["result"]), (200, "alerted"))
        self.assertEqual([c[0] for c in calls], ["GET", "PUT", "PUT"])
        self.assertTrue(calls[0][1].endswith("/contents/plans/%s.json?ref=main" % DAY))
        first, second = calls[1][2], calls[2][2]
        self.assertNotIn("sha", first)  # 作るときは sha なし
        self.assertEqual(second["sha"], "created1")  # 結果は claimed の応答の sha で書く
        self.assertEqual(json.loads(base64.b64decode(first["content"]))["watchdog"]["state"], "claimed")
        self.assertEqual(json.loads(base64.b64decode(second["content"]))["watchdog"]["state"], "sent")
        gmail_calls = [r for r in sent if "gmail.googleapis.com" in r.full_url]
        self.assertEqual(len(gmail_calls), 1)
        self.assertEqual(len(lines(out)), 1)
        self.assertNotIn(PAT, out)


class HandlerTest(unittest.TestCase):
    """handler に要求を通す（試験カードの cron_morning の試験と同じ、メモリ上の要求）。"""

    class FakeSocket:
        def __init__(self, raw):
            self.raw, self.sent = raw, b""

        def makefile(self, *args, **kwargs):
            return io.BytesIO(self.raw)

        def sendall(self, data):
            self.sent += bytes(data)

    def request(self, method="GET", auth=None, env=ENV, store=None, send=None):
        class H(watchdog.handler):
            pass

        H.env = env
        H.store = store
        H.send = staticmethod(send or FakeSend())
        H.clock = staticmethod(lambda: NOW)
        head = ["%s /api/watchdog HTTP/1.1" % method, "Host: example.invalid"]
        if auth is not None:
            head.append("Authorization: %s" % auth)
        sock = self.FakeSocket(("\r\n".join(head) + "\r\n\r\n").encode("latin-1"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            H(sock, ("127.0.0.1", 0), None)
        header, _, body = sock.sent.partition(b"\r\n\r\n")
        return int(header.split()[1]), header.decode("latin-1"), body, out.getvalue()

    def test_get_with_good_secret_and_sent_notice_is_200_ok(self):
        store = FakeStore({PATH: {"notice": {"state": "sent"}}})
        status, header, body, out = self.request(auth=GOOD, store=store)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True, "result": "ok"})
        self.assertIn("Cache-Control: no-store", header)
        self.assertEqual(len(lines(out)), 1)

    def test_get_without_secret_is_401(self):
        status, _, body, out = self.request(auth=None, store=UnusedStore())
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(body)["error"], "unauthorized")
        self.assertIn("status=401 result=unauthorized", out)

    def test_non_latin1_secret_header_does_not_crash(self):
        # ヘッダーは latin-1 で読まれる。0xe9 は合わない扱いで 401
        status, _, _, _ = self.request(auth="Bearer \xe9", store=UnusedStore())
        self.assertEqual(status, 401)

    def test_other_methods_are_405_with_allow_get_and_one_log_line(self):
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"):
            with self.subTest(method=method):
                status, header, body, out = self.request(method, auth=GOOD, store=UnusedStore())
                self.assertEqual(status, 405)
                self.assertIn("Allow: GET", header)
                self.assertIn("status=405 result=method_not_allowed", out)
                self.assertEqual(len(lines(out)), 1)
                self.assertRegex(out.strip(), LINE_RE)
                if method == "HEAD":
                    self.assertEqual(body, b"")

    def test_dry_run_through_the_handler_touches_nothing(self):
        env = {k: v for k, v in ENV.items() if k != "MAIL_SEND_ENABLED"}
        send = FakeSend()
        status, _, body, out = self.request(auth=GOOD, env=env, store=UnusedStore(), send=send)
        self.assertEqual((status, json.loads(body)["result"]), (200, "dry-run"))
        self.assertEqual(send.calls, [])
        self.assertIn("result=dry-run", out)

    def test_alert_through_the_handler_mails_once(self):
        store, send = FakeStore(), FakeSend()
        status, _, body, out = self.request(auth=GOOD, store=store, send=send)
        self.assertEqual((status, json.loads(body)["result"]), (200, "alerted"))
        self.assertEqual(len(send.calls), 1)
        for value in SECRET_VALUES:
            self.assertNotIn(value, out)
            self.assertNotIn(value.encode(), body)


if __name__ == "__main__":
    unittest.main()
