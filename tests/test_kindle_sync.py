"""Tests for api/kindle_sync.py（Kindle 同期の受け口）。
実行：cd 90.mybrain/cards && python3 -m unittest discover -s tests -p 'test_kindle_sync.py' -v

通信はすべて偽物：GitHub は FakeRepo（kindle-highlights と mybrain-cards の2つ。Contents・Git Trees の最小の写し。
sha の食い違いは 409・422）、Notion と Claude は偽の opener、Gmail は偽の mailer。鍵・本・文はすべて作り話。
設計：.claude/flows/20261204_vercel-only-design/設計書_cards.md §5（段1〜3・pending・dry-run）・§6（ログの行）。
"""
import base64
import contextlib
import io
import json
import os
import re
import sys
import unittest
import urllib.error
from datetime import datetime, timezone
from urllib.parse import unquote

import card_fixtures as F

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "api"))
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import github_store  # noqa: E402
import gmail_sender  # noqa: E402
import kindle_sync  # noqa: E402

kindle_sync.READ_WORKERS = 1  # 順番を決めて確かめる

SECRET = "fake-cron-secret-0123456789"
PAT = "fake-github-pat-9876543210"
NOTION = "fake-notion-token-5555"
CLAUDE = "fake-anthropic-key-4444"
MAIL_TO = "recipient@example.invalid"
ENV = {
    "CRON_SECRET": SECRET, "GITHUB_PAT": PAT, "NOTION_TOKEN": NOTION, "NOTION_DB_ID": "fake-db-id",
    "ANTHROPIC_API_KEY": CLAUDE, "MAIL_SEND_ENABLED": "1",
    "GMAIL_CLIENT_ID": "fake-client-id", "GMAIL_CLIENT_SECRET": "fake-client-secret",
    "GMAIL_REFRESH_TOKEN": "fake-refresh-token", "MAIL_FROM": "sender@example.invalid", "MAIL_TO": MAIL_TO,
}
SECRET_VALUES = (SECRET, PAT, NOTION, CLAUDE, "fake-client-id", "fake-client-secret", "fake-refresh-token",
                 MAIL_TO, "sender@example.invalid")
GOOD = "Bearer %s" % SECRET
NOW = datetime(2026, 12, 7, 14, 0, 7, 123456, tzinfo=timezone.utc)  # JST は 2026-12-07 23:00:07
STARTED = "2026-12-07T14:00:07+00:00"
LAST = "2026-12-06T14:00:05+00:00"
DAY = "2026-12-07"


# ---------------------------------------------------------------- 偽物
class FakeRepo:
    """1つのリポジトリの Contents API と Git Trees API の最小の写し。transport として渡す。"""

    def __init__(self, repo, files=None, log=None):
        self.repo = repo
        self.files = {}
        self._n = 0
        self.log = log if log is not None else []  # 2つのリポジトリで共有する (repo, 'PUT'|'GET', path) の記録
        self.puts = []
        self.fail = {}  # (method, 部分文字列) -> HTTP の番号
        self.before_put = []  # 次の PUT の直前に呼ぶ関数（他の起動の割り込み）
        for path, data in (files or {}).items():
            self.put(path, data)

    def put(self, path, data):
        self._n += 1
        sha = "%s-sha%04d" % (self.repo[-4:], self._n)
        self.files[path] = (data if isinstance(data, bytes) else data.encode("utf-8"), sha)
        return sha

    def text(self, path):
        return self.files[path][0].decode("utf-8")

    def json(self, path):
        return json.loads(self.text(path))

    def __call__(self, method, url, headers, body):
        prefix = "https://api.github.com/repos/%s/" % self.repo
        assert url.startswith(prefix), url
        assert headers["Authorization"] == "Bearer " + PAT
        rest = url[len(prefix):]
        if rest.startswith("git/trees/"):
            self.log.append((self.repo, "TREE", ""))
            forced = self._forced(method, "git/trees")
            if forced:
                return forced, b"{}"
            tree = [{"path": p, "type": "blob", "sha": s} for p, (_, s) in self.files.items() if "/" not in p]
            tree.append({"path": ".sync", "type": "tree", "sha": "x"})
            return 200, json.dumps({"tree": tree}).encode()
        path = unquote(rest[len("contents/"):].split("?", 1)[0])
        self.log.append((self.repo, method, path))
        forced = self._forced(method, path)
        if forced:
            return forced, b"{}"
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
        self.puts.append(path)
        sha = self.put(path, data)
        return (200 if exists else 201), json.dumps({"content": {"sha": sha}}).encode()

    def _forced(self, method, key):
        for (m, part), status in self.fail.items():
            if m == method and part in key:
                return status
        return None


class Resp:
    def __init__(self, obj):
        self.body = json.dumps(obj).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.body


def http_error(url, code):
    return urllib.error.HTTPError(url, code, "x", {}, io.BytesIO(b"{}"))


def quote(text, loc, memo=""):
    lines = ([text] if text else []) + ["Tags: ", "Memo: " + memo, "Location: %s" % loc]
    return {"type": "quote", "quote": {"rich_text": [{"plain_text": "\n".join(lines),
                                                       "href": "https://example.test/?location=%s" % loc}]}}


def page(pid, title, last="2026-12-07", author="著者X"):
    return {"id": pid, "properties": {
        "Title": {"type": "title", "title": [{"plain_text": title}]},
        "Author": {"type": "rich_text", "rich_text": [{"plain_text": author}]},
        "LinkToBookNotionZ": {"type": "url", "url": "https://example.test/book"},
        "LastHighlighted": {"type": "date", "date": {"start": last}}}}


class FakeNotionClaude:
    """Notion（databases/query・blocks/children）と Claude（tags・cards）の偽の opener。"""

    def __init__(self, pages=None, blocks=None, card_answer=None, tag_answer='["テスト/大"]'):
        self.pages = pages or []
        self.blocks = blocks or {}  # page id -> [block]
        self.card_answer = card_answer
        self.tag_answer = tag_answer
        self.queries = []  # databases/query に送った body
        self.claude_calls = []  # 送った body（鍵は別）
        self.fail = {}  # "notion" / "claude-cards" / "claude-tags" -> HTTP の番号

    def __call__(self, req, timeout=None):
        url = req.full_url
        body = json.loads(req.data.decode()) if req.data else None
        if url.startswith("https://api.notion.com/v1/"):
            assert req.get_header("Authorization") == "Bearer " + NOTION
            if self.fail.get("notion"):
                raise http_error(url, self.fail["notion"])
            if "/query" in url:
                self.queries.append(body)
                return Resp({"results": self.pages, "has_more": False})
            pid = url.split("/blocks/")[1].split("/children")[0]
            return Resp({"results": self.blocks.get(pid, []), "has_more": False})
        assert url == "https://api.anthropic.com/v1/messages", url
        assert req.get_header("X-api-key") == CLAUDE
        self.claude_calls.append(body)
        kind = "claude-cards" if "output_config" in body else "claude-tags"
        if self.fail.get(kind):
            raise http_error(url, self.fail[kind])
        if kind == "claude-tags":
            return Resp({"content": [{"type": "text", "text": self.tag_answer}], "stop_reason": "end_turn"})
        return Resp({"content": [{"type": "text", "text": json.dumps(self.card_answer or {"book": "", "cards": []})}],
                     "stop_reason": "end_turn"})


class FakeMailer:
    def __init__(self, error=None, events=None):
        self.error, self.calls, self.events = error, [], events

    def __call__(self, to, subject, body):
        self.calls.append((to, subject, body))
        if self.events is not None:
            self.events.append(("mail", "mail", ""))
        if self.error:
            raise self.error
        return "msg-id"


def card_text(book, src, loc="10"):
    ev = "> 既存の引用。\n\n[Kindle location %s](https://example.test/?location=%s)\n\n原本：`raw/kindle/%s`" % (
        loc, loc, src)
    return F.make_card(evidence=ev, book=book, status="要復習", next_review="2026-10-04")


def existing_book_md(highlight_texts, title="既存の本"):
    from kindle import highlights as hl
    fm = "---\ntitle: %s\nsource:\nauthor: 著者X\npublished:\ncreated: 2026-10-01\ndescription:\ntags:\nlast_highlighted: 2026-12-01\n---\n" % title
    return fm + "\n" + "".join(hl.render_highlight({"text": t, "tags": "", "memo": "", "loc": str(i),
                                                     "url": "https://example.test/?location=%d" % i})
                               for i, t in enumerate(highlight_texts, 10))


NEW_ANSWER = {"book": "新しい本", "cards": [
    {"title": "新しい本の要点", "loc": "10", "quote": "架空の一文目", "claim": "架空の主張。", "tags": ["テスト"]}]}


class World:
    """kindle-highlights・mybrain-cards・Notion・Claude・Gmail を1組にしたもの。既定は『新しい本が1冊ある夜』。"""

    def __init__(self, state=None, new_book=True, mailer=None):
        self.log = []
        kfiles = {
            "既存の本.md": existing_book_md(["既存の文"]),
            ".sync/tags_vocab.txt": "テスト/大\t試験用の語彙\n",
        }
        if state is not None:
            kfiles[".sync/state.json"] = json.dumps(state)
        self.kindle = FakeRepo("horiken1977/kindle-highlights", kfiles, self.log)
        self.cards = FakeRepo("horiken1977/mybrain-cards", {
            "既存カード.md": card_text("既存の本", "既存の本.md"),
        }, self.log)
        pages, blocks = [], {}
        if new_book:
            pages = [page("p1", "新しい本")]
            blocks = {"p1": [quote("架空の一文目", 10, memo="メモあり"), quote("架空の二文目", 20)]}
        self.api = FakeNotionClaude(pages, blocks, NEW_ANSWER)
        self.mailer = mailer or FakeMailer(events=self.log)

    kindle_transport = None  # 試験が差し替える（None なら self.kindle）
    clock = None

    def call(self, query="", env=None, auth=GOOD, now=NOW, check_secrets=True):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status, obj = kindle_sync.run(
                auth, query, dict(ENV if env is None else env), now,
                kindle_store_factory=lambda e: github_store.GitHubStore(
                    e["GITHUB_PAT"], repo=self.kindle.repo, transport=self.kindle_transport or self.kindle),
                cards_store_factory=lambda e: github_store.GitHubStore(e["GITHUB_PAT"], repo=self.cards.repo,
                                                                      transport=self.cards),
                notion_factory=lambda e: kindle_sync.Notion(e["NOTION_TOKEN"], e["NOTION_DB_ID"], opener=self.api,
                                                            sleep=lambda s: None),
                claude_opener=self.api, mailer=self.mailer, **({"clock": self.clock} if self.clock else {}))
        line = out.getvalue()
        if check_secrets:
            for secret in SECRET_VALUES:
                self.assertNoSecret = None
                assert secret not in line + err.getvalue() + json.dumps(obj), secret
        return status, obj, line, err.getvalue()

    def puts(self):
        return [(r, p) for (r, m, p) in self.log if m == "PUT"]

    def state(self):
        return self.kindle.json(".sync/state.json")


def one_line(tc, line, status, result):
    tc.assertEqual(len(line.strip().splitlines()), 1, line)
    tc.assertRegex(line, r"^kindle-sync: utc=2026-12-07T14:00:07Z jst=2026-12-07T23:00:07\+09:00 "
                         r"status=%d result=%s( |$)" % (status, re.escape(result)))


# ---------------------------------------------------------------- 認証・設定
class AuthTest(unittest.TestCase):
    def test_bad_secret_is_401_and_nothing_outside_is_called(self):
        for auth in (None, "", "Bearer ", "Bearer wrong", SECRET, "token " + SECRET, GOOD + "x", "Bearer \xe9"):
            with self.subTest(auth=auth):
                w = World()
                status, obj, line, _ = w.call(query="dry_run=1&full=1", auth=auth)
                self.assertEqual((status, obj["ok"], obj["result"]), (401, False, "unauthorized"))
                one_line(self, line, 401, "unauthorized")
                self.assertNotIn("books=", line)
                self.assertEqual((w.log, w.api.queries, w.api.claude_calls, w.mailer.calls), ([], [], [], []))

    def test_unset_cron_secret_rejects_everything(self):
        env = {k: v for k, v in ENV.items() if k != "CRON_SECRET"}
        w = World()
        status, _, _, _ = w.call(env=env, auth="Bearer None")
        self.assertEqual(status, 401)
        self.assertEqual(w.log, [])

    def test_missing_keys_are_500_server_not_configured_without_naming_the_key(self):
        for name in ("GITHUB_PAT", "NOTION_TOKEN", "NOTION_DB_ID", "ANTHROPIC_API_KEY"):
            with self.subTest(name=name):
                w = World()
                env = {k: v for k, v in ENV.items() if k != name}
                status, obj, line, _ = w.call(env=env, check_secrets=False)
                self.assertEqual((status, obj["result"]), (500, "server_not_configured"))
                one_line(self, line, 500, "server_not_configured")
                self.assertNotIn(name, line + json.dumps(obj))
                self.assertEqual((w.log, w.api.queries), ([], []))

    def test_missing_gmail_keys_stop_before_anything_is_written_but_not_a_dry_run(self):
        for name in ("GMAIL_REFRESH_TOKEN", "MAIL_TO", "MAIL_FROM"):
            with self.subTest(name=name):
                w = World()
                env = {k: v for k, v in ENV.items() if k != name}
                status, obj, _, _ = w.call(env=env, check_secrets=False)
                self.assertEqual((status, obj["result"]), (500, "server_not_configured"))
                self.assertEqual(w.puts(), [])
                status, obj, _, _ = World().call(query="dry_run=1", env=env, check_secrets=False)
                self.assertEqual((status, obj["result"]), (200, "dry-run"))  # 送らないので鍵は要らない


# ---------------------------------------------------------------- dry-run
class DryRunTest(unittest.TestCase):
    def check_dry(self, w, status, obj, line):
        self.assertEqual((status, obj["result"]), (200, "dry-run"))
        one_line(self, line, 200, "dry-run")
        self.assertIn("books=1 cards=1", line)
        self.assertEqual(w.puts(), [])  # Contents API には何も書かない
        self.assertEqual(w.mailer.calls, [])  # Gmail にも送らない
        self.assertEqual((obj["md"], obj["card_files"]), (1, 1))  # 書く予定の md が1冊・カードが1枚
        self.assertEqual(len(w.api.claude_calls), 2)  # タグの案とカードの下書きは聞く（読みと同じ扱い）

    def test_dry_run_query_reads_and_plans_but_writes_and_sends_nothing(self):
        for q in ("dry_run=1", "dry_run=true", "full=1&dry_run=1", "dry_run=1&unknown=x"):
            with self.subTest(q=q):
                w = World()
                status, obj, line, _ = w.call(query=q)
                self.check_dry(w, status, obj, line)

    def test_not_enabled_is_a_dry_run_too(self):
        for value in (None, "", "0", "true"):
            with self.subTest(value=value):
                w = World()
                env = {k: v for k, v in ENV.items() if k != "MAIL_SEND_ENABLED"}
                if value is not None:
                    env["MAIL_SEND_ENABLED"] = value
                status, obj, line, _ = w.call(env=env)
                self.check_dry(w, status, obj, line)

    def test_dry_run_is_not_blocked_by_todays_notice(self):
        w = World(state={"last_synced_at": LAST, "notice": {"date": DAY, "state": "sent"}})
        status, obj, _, _ = w.call(query="dry_run=1")
        self.assertEqual((status, obj["result"]), (200, "dry-run"))

    def test_other_query_values_are_not_a_dry_run(self):
        w = World()
        status, obj, _, _ = w.call(query="dry_run=0&dryrun=1&dry-run=1")
        self.assertEqual((status, obj["result"]), (200, "sent"))


# ---------------------------------------------------------------- 通しの1回
class FullRunTest(unittest.TestCase):
    def test_writes_in_order_sends_once_and_advances_the_time_last(self):
        w = World(state={"last_synced_at": LAST})
        status, obj, line, _ = w.call()
        self.assertEqual((status, obj["result"]), (200, "sent"))
        one_line(self, line, 200, "sent")
        self.assertIn("books=1 cards=1", line)
        # 順番：pending → カード → recent → md → claimed → メール → 結果 → 前回の時刻
        seq = [p for (_r, m, p) in w.log if m in ("PUT", "mail")]
        self.assertEqual(seq, [
            ".sync/state.json", "新しい本の要点.md", "recent_books.json", "新しい本.md",
            ".sync/state.json", "", ".sync/state.json", ".sync/state.json"])
        # 本の md
        md = w.kindle.text("新しい本.md")
        self.assertIn("title: 新しい本", md)
        self.assertIn("> 架空の一文目", md)
        self.assertIn('  - "テスト/大"', md)  # 新しい本のタグ（語彙から）
        # カードと一覧
        self.assertIn("book: \"[[entities/新しい本]]\"", w.cards.text("新しい本の要点.md"))
        self.assertIn("next_review: 2026-12-07", w.cards.text("新しい本の要点.md"))
        recent = w.cards.json("recent_books.json")
        self.assertEqual(recent["updated"], DAY)
        # 一覧は今ある（今夜作る前の）カードの本から作る：元の kindle_update と同じ。新しい本は翌晩から入る
        self.assertEqual(recent["windows"], {"365": ["既存の本"], "183": ["既存の本"]})
        # state
        st = w.state()
        self.assertEqual(st["last_synced_at"], STARTED)  # 段1の前に取った開始の時刻（終わった時刻ではない）
        self.assertEqual(st["notice"]["state"], "sent")
        self.assertEqual(st["notice"]["date"], DAY)
        self.assertNotIn("pending", st)
        self.assertNotIn("pending_unknown", st)
        # メール
        self.assertEqual(len(w.mailer.calls), 1)
        to, subject, body = w.mailer.calls[0]
        self.assertEqual(to, MAIL_TO)
        self.assertIn("Kindleハイライト復習 2026/12/06", subject)
        self.assertIn("架空の一文目", body)
        self.assertIn("💬 メモあり", body)
        self.assertIn("新しいカード：新しい本の要点（新しい本）", body)
        self.assertIn("Vercel（mybrain-cards）から自動送信", body)
        self.assertNotIn("GitHub Actions", body)

    def test_first_run_mails_only_the_list(self):
        w = World()  # state.json がない（初回）
        status, obj, _, _ = w.call()
        self.assertEqual((status, obj["result"]), (200, "sent"))
        self.assertIn("同期を開始しました", w.mailer.calls[0][1])
        self.assertEqual(w.api.queries[0].get("filter"), None)  # 全件
        self.assertEqual(w.state()["last_synced_at"], STARTED)

    def test_reads_from_last_time_with_ten_minutes_overlap_and_full_ignores_it(self):
        w = World(state={"last_synced_at": LAST}, new_book=False)
        w.call()
        self.assertEqual(w.api.queries[0]["filter"]["last_edited_time"]["on_or_after"], "2026-12-06T13:50:05+00:00")
        w = World(state={"last_synced_at": LAST}, new_book=False)
        w.call(query="full=1")
        self.assertNotIn("filter", w.api.queries[0])

    def test_nothing_new_sends_nothing_but_advances_the_time(self):
        w = World(state={"last_synced_at": LAST}, new_book=False)
        status, obj, line, _ = w.call()
        self.assertEqual((status, obj["result"]), (200, "nothing_new"))
        one_line(self, line, 200, "nothing_new")
        self.assertIn("books=0 cards=0", line)
        self.assertEqual(w.mailer.calls, [])
        self.assertEqual(w.state()["last_synced_at"], STARTED)
        self.assertNotIn("notice", w.state())
        self.assertEqual(w.kindle.puts, [".sync/state.json"])  # md は書かない
        self.assertEqual(w.cards.puts, ["recent_books.json"])  # 一覧だけは毎晩書く

    def test_rerun_does_not_duplicate_rows_or_cards(self):
        w = World(state={"last_synced_at": LAST})
        w.call()
        md_before = w.kindle.text("新しい本.md")
        w.api.claude_calls.clear()
        w.kindle.put(".sync/state.json", json.dumps({"last_synced_at": LAST}))  # 前回の時刻を戻して同じ範囲を読み直す
        status, obj, _, _ = w.call(now=datetime(2026, 12, 8, 14, 0, 7, tzinfo=timezone.utc))
        self.assertEqual((status, obj["result"]), (200, "nothing_new"))
        self.assertEqual(w.kindle.text("新しい本.md"), md_before)
        self.assertEqual(len([p for p in w.cards.files if p.startswith("新しい本")]), 1)

    def test_query_other_than_dry_run_and_full_is_ignored(self):
        w = World(state={"last_synced_at": LAST}, new_book=False)
        w.call(query="since=2020-01-01&no_email=1&cards_backfill=1")
        self.assertEqual(w.api.queries[0]["filter"]["last_edited_time"]["on_or_after"], "2026-12-06T13:50:05+00:00")

    def test_already_today_does_not_touch_anything(self):
        for st in ("claimed", "sent", "unknown"):
            with self.subTest(st=st):
                w = World(state={"last_synced_at": LAST, "notice": {"date": DAY, "state": st}})
                status, obj, line, _ = w.call()
                self.assertEqual((status, obj["result"]), (200, "already"))
                one_line(self, line, 200, "already")
                self.assertEqual((w.puts(), w.api.queries, w.mailer.calls), ([], [], []))

    def test_yesterdays_notice_or_failed_does_not_block(self):
        for notice in ({"date": "2026-12-06", "state": "sent"}, {"date": DAY, "state": "failed"}):
            with self.subTest(notice=notice):
                w = World(state={"last_synced_at": LAST, "notice": notice})
                self.assertEqual(w.call()[1]["result"], "sent")


# ---------------------------------------------------------------- pending・結果
class PendingTest(unittest.TestCase):
    def test_pending_is_written_before_any_content_and_survives_a_mail_failure(self):
        w = World(state={"last_synced_at": LAST}, mailer=FakeMailer(error=gmail_sender.GmailError("送信が 500")))
        status, obj, line, _ = w.call()
        self.assertEqual((status, obj["result"]), (502, "failed"))
        self.assertIn("upstream=gmail:500", line)
        st = w.state()
        self.assertEqual(st["notice"]["state"], "failed")
        self.assertEqual(len(st["pending"]["highlights"]), 2)
        self.assertEqual(st["pending"]["cards"]["new_cards"][0]["title"], "新しい本の要点")
        self.assertEqual(st["last_synced_at"], STARTED)  # md は書けているので進める。取り戻しは pending で

    def test_failed_mail_is_retried_next_time_together_with_new_items(self):
        w = World(state={"last_synced_at": LAST}, mailer=FakeMailer(error=gmail_sender.GmailError("送信が 500")))
        w.call()
        w.mailer = FakeMailer()
        w.api.pages, w.api.blocks = [], {}  # 次の晩は Notion に増えた分がない
        status, obj, _, _ = w.call(now=datetime(2026, 12, 8, 14, 0, 7, tzinfo=timezone.utc))
        self.assertEqual((status, obj["result"]), (200, "sent"))
        self.assertEqual(len(w.mailer.calls), 1)
        self.assertIn("架空の一文目", w.mailer.calls[0][2])
        st = w.state()
        self.assertNotIn("pending", st)
        self.assertEqual(st["notice"]["date"], "2026-12-08")
        self.assertEqual(st["notice"]["state"], "sent")

    def test_same_keys_are_not_added_twice(self):
        from kindle import highlights as hl
        h = {"text": "文", "tags": "", "memo": "", "loc": "1", "url": ""}
        c = {"title": "本", "file": "本.md", "new": [h], "memo_updates": []}
        once = kindle_sync.merge_pending(None, [c], {"new_cards": [{"title": "t", "book": "b"}]}, False)
        twice = kindle_sync.merge_pending(once, [c], {"new_cards": [{"title": "t", "book": "b"}]}, False)
        self.assertEqual(twice, once)
        self.assertEqual(len(twice["highlights"]), 1)
        self.assertEqual(len(twice["cards"]["new_cards"]), 1)
        self.assertEqual(hl.hl_key(twice["highlights"][0]["h"]), hl.hl_key(h))

    def test_unknown_moves_pending_and_is_never_resent(self):
        w = World(state={"last_synced_at": LAST},
                  mailer=FakeMailer(error=gmail_sender.SendUnknown("送信が途中で終わった（TimeoutError）")))
        status, obj, line, _ = w.call()
        self.assertEqual((status, obj["result"]), (502, "unknown"))
        self.assertIn("upstream=gmail:none", line)
        st = w.state()
        self.assertEqual(st["notice"]["state"], "unknown")
        self.assertNotIn("pending", st)
        self.assertEqual(len(st["pending_unknown"]), 1)
        self.assertEqual(len(st["pending_unknown"][0]["pending"]["highlights"]), 2)
        self.assertEqual(st["last_synced_at"], STARTED)
        # 翌日は Notion に増えた分がなくても、pending_unknown は送らない
        w.mailer = FakeMailer()
        w.api.pages, w.api.blocks = [], {}
        status, obj, _, _ = w.call(now=datetime(2026, 12, 8, 14, 0, 7, tzinfo=timezone.utc))
        self.assertEqual((status, obj["result"]), (200, "nothing_new"))
        self.assertEqual(w.mailer.calls, [])
        self.assertEqual(len(w.state()["pending_unknown"]), 1)  # 本人が見て消すか戻す

    def test_state_sha_chain_uses_each_put_response(self):
        """state.json は最大4回書き、2回目からは直前の PUT の応答の sha で書く（途中で読み直さない）。"""
        w = World(state={"last_synced_at": LAST})
        w.call()
        state_gets = [1 for (r, m, p) in w.log if m == "GET" and p == ".sync/state.json"]
        self.assertEqual(len(state_gets), 1)
        self.assertEqual(len([p for p in w.kindle.puts if p == ".sync/state.json"]), 4)

    def hook_state_put(self, w, nth, action):
        """kindle の state.json への nth 回目の PUT の直前に action を呼ぶ transport を w に入れる。"""
        n = {"c": 0}
        orig = w.kindle.__call__

        def hooked(method, url, headers, body):
            if method == "PUT" and ".sync/state.json" in url:
                n["c"] += 1
                if n["c"] == nth:
                    action()
            return orig(method, url, headers, body)

        w.kindle_transport = hooked

    def test_claim_conflict_is_skipped_and_nothing_is_sent_or_advanced(self):
        w = World(state={"last_synced_at": LAST})
        # 1回目の PUT が pending、2回目が claimed。claimed の直前にほかの起動が先に claimed を書く
        self.hook_state_put(w, 2, lambda: w.kindle.put(".sync/state.json", json.dumps(
            {"last_synced_at": LAST, "notice": {"date": DAY, "state": "claimed"}})))
        status, obj, line, _ = w.call()
        self.assertEqual((status, obj["result"]), (200, "skipped"))
        one_line(self, line, 200, "skipped")
        self.assertEqual(w.mailer.calls, [])
        self.assertEqual(w.state()["last_synced_at"], LAST)  # 進めない

    def test_pending_write_conflict_is_retried_once_then_conflict(self):
        w = World(state={"last_synced_at": LAST})
        w.kindle.before_put = [lambda: w.kindle.put(".sync/state.json", json.dumps({"last_synced_at": LAST}))]
        status, obj, _, _ = w.call()
        self.assertEqual(obj["result"], "sent")  # 1回の食い違いは読み直して足し直す
        w = World(state={"last_synced_at": LAST})
        bump = lambda: w.kindle.put(".sync/state.json", json.dumps({"last_synced_at": LAST}))
        w.kindle.before_put = [bump, bump]  # 読み直したあとの PUT も食い違う
        status, obj, line, _ = w.call()
        self.assertEqual((status, obj["result"]), (502, "failed"))
        self.assertEqual(w.mailer.calls, [])
        self.assertEqual(w.cards.puts, [])
        self.assertEqual(w.kindle.puts, [])

    def test_last_time_conflict_is_retried_once_then_conflict_and_not_advanced(self):
        w = World(state={"last_synced_at": LAST}, new_book=False)
        w.kindle.before_put = [lambda: w.kindle.put(".sync/state.json", json.dumps({"last_synced_at": LAST}))]
        status, obj, _, _ = w.call()
        self.assertEqual(obj["result"], "nothing_new")  # 読み直して足し直す
        self.assertEqual(w.state()["last_synced_at"], STARTED)
        w = World(state={"last_synced_at": LAST}, new_book=False)
        bump = lambda: w.kindle.put(".sync/state.json", json.dumps({"last_synced_at": LAST}))
        w.kindle.before_put = [bump, bump]
        status, obj, line, _ = w.call()
        self.assertEqual((status, obj["result"]), (409, "conflict"))
        one_line(self, line, 409, "conflict")
        self.assertEqual(w.state()["last_synced_at"], LAST)

    def test_result_conflict_rereads_and_writes_only_the_result_without_resending(self):
        w = World(state={"last_synced_at": LAST})

        def other():  # 結果の書き込みの直前に、ほかが state.json に項目を足す（notice は claimed のまま）
            cur = w.kindle.json(".sync/state.json")
            cur["other"] = "x"
            w.kindle.put(".sync/state.json", json.dumps(cur))

        self.hook_state_put(w, 3, other)
        status, obj, line, _ = w.call()
        self.assertEqual((status, obj["result"]), (200, "sent"))
        self.assertEqual(len(w.mailer.calls), 1)  # 送り直さない
        st = w.state()
        self.assertEqual(st["notice"]["state"], "sent")
        self.assertEqual(st["other"], "x")  # 割り込んだ書き込みは消さない
        self.assertNotIn("pending", st)
        self.assertEqual(st["last_synced_at"], STARTED)


# ---------------------------------------------------------------- 途中で落ちる
class FailureTest(unittest.TestCase):
    def test_md_write_conflict_stops_before_mail_and_keeps_the_time(self):
        w = World(state={"last_synced_at": LAST})
        w.kindle.before_put = [lambda: None, lambda: w.kindle.put("新しい本.md", "他の起動が先に作った")]
        # PUT の順は state(pending) → 新しい本.md。後者の直前に、同じ名前のファイルが先に作られる（sha なしは 422）
        status, obj, line, _ = w.call()
        self.assertEqual((status, obj["result"]), (502, "failed"))
        self.assertIn("upstream=github:422", line)
        self.assertEqual(w.mailer.calls, [])
        st = w.state()
        self.assertEqual(st["last_synced_at"], LAST)
        self.assertIn("pending", st)  # 増えた分は先に書いてある

    def test_card_write_failure_stops_before_md_and_mail(self):
        w = World(state={"last_synced_at": LAST})
        w.cards.fail[("PUT", "新しい本")] = 403
        status, obj, line, _ = w.call()
        self.assertEqual((status, obj["result"]), (502, "failed"))
        self.assertIn("upstream=github:403", line)
        self.assertNotIn("新しい本.md", w.kindle.files)
        self.assertEqual(w.mailer.calls, [])
        self.assertEqual(w.state()["last_synced_at"], LAST)

    def test_upstream_status_and_reason_in_the_log_for_every_service(self):
        cases = [
            ("github read 401", lambda w: w.kindle.fail.update({("GET", ".sync/state.json"): 401}), 502,
             "failed", "upstream=github:401 reason=StoreError"),
            ("github tree 500", lambda w: w.cards.fail.update({("GET", "git/trees"): 500}), 502,
             "failed", "upstream=github:500"),
            ("notion 401", lambda w: w.api.fail.update({"notion": 401}), 502, "failed",
             "upstream=notion:401 reason=NotionError"),
            ("notion 403", lambda w: w.api.fail.update({"notion": 403}), 502, "failed", "upstream=notion:403"),
        ]
        for name, setup, status, result, expect in cases:
            with self.subTest(name=name):
                w = World(state={"last_synced_at": LAST})
                setup(w)
                got, obj, line, _ = w.call()
                self.assertEqual((got, obj["result"]), (status, result))
                self.assertIn(expect, line)
                self.assertEqual(w.puts(), [])
                self.assertEqual(w.mailer.calls, [])

    def test_notion_5xx_is_retried_then_succeeds_and_gives_up_after_five(self):
        sleeps, n = [], {"c": 0}

        def flaky(req, timeout=None):
            n["c"] += 1
            if n["c"] < 3:
                raise http_error(req.full_url, 503)
            return Resp({"results": ["ok"], "has_more": False})

        notion = kindle_sync.Notion("t", "d", opener=flaky, sleep=sleeps.append)
        self.assertEqual(notion.query_pages(None), ["ok"])
        self.assertEqual(len(sleeps), 2)

        def always(req, timeout=None):
            raise http_error(req.full_url, 429)

        with self.assertRaises(kindle_sync.NotionError) as cm:
            kindle_sync.Notion("t", "d", opener=always, sleep=lambda s: None).query_pages(None)
        self.assertEqual(cm.exception.status, 429)

    def test_claude_card_failure_is_reported_in_the_mail_and_the_log_but_the_sync_goes_on(self):
        w = World(state={"last_synced_at": LAST})
        w.api.fail["claude-cards"] = 401
        status, obj, line, _ = w.call()
        self.assertEqual((status, obj["result"]), (200, "sent"))
        self.assertIn("upstream=anthropic:401 reason=ClaudeError", line)
        self.assertIn("cards=0", line)
        body = w.mailer.calls[0][2]
        self.assertIn("Cards の更新に失敗しました", body)
        self.assertIn("架空の一文目", body)  # ハイライトのメールは送る
        self.assertIn("新しい本.md", w.kindle.files)

    def test_claude_tag_failure_leaves_tags_empty_and_goes_on(self):
        w = World(state={"last_synced_at": LAST})
        w.api.fail["claude-tags"] = 500
        status, obj, _, err = w.call()
        self.assertEqual((status, obj["result"]), (200, "sent"))
        self.assertNotIn('  - "', w.kindle.text("新しい本.md"))
        self.assertIn("HTTP 500", err)  # 標準エラーに HTTP の番号（元の kindle_tags の警告）

    def test_mail_failure_kinds_log_status_and_reason(self):
        for err, status, result, expect in (
                (gmail_sender.GmailError("送信が 403"), 502, "failed", "upstream=gmail:403"),
                (RuntimeError("x"), 500, "failed", "reason=RuntimeError")):
            with self.subTest(err=err):
                w = World(state={"last_synced_at": LAST}, mailer=FakeMailer(error=err))
                got, obj, line, _ = w.call()
                self.assertEqual((got, obj["result"]), (status, result))
                self.assertIn(expect, line)

    def test_broken_state_json_is_not_overwritten(self):
        w = World(state={"last_synced_at": LAST})
        w.kindle.put(".sync/state.json", "{壊れた")
        status, obj, line, _ = w.call()
        self.assertEqual((status, obj["result"]), (502, "failed"))
        self.assertIn("reason=state_unreadable", line)
        self.assertEqual(w.puts(), [])

    def test_time_budget_stops_before_writing(self):
        w = World(state={"last_synced_at": LAST})
        ticks = iter([0] + [1000] * 100)  # 1回目（deadline を決める）だけ0、あとは時間切れ
        w.clock = lambda: next(ticks)
        status, obj, line, _ = w.call()
        self.assertEqual((status, obj["result"]), (504, "failed"))
        self.assertIn("reason=time_budget", line)
        self.assertEqual((w.puts(), w.mailer.calls), ([], []))


# ---------------------------------------------------------------- ログの行・鍵
class LogTest(unittest.TestCase):
    def test_log_line_never_carries_titles_highlights_or_addresses(self):
        w = World(state={"last_synced_at": LAST})
        _, obj, line, err = w.call()
        for text in ("新しい本", "架空の一文目", "メモあり", MAIL_TO, "既存の本"):
            self.assertNotIn(text, line)
            self.assertNotIn(text, json.dumps(obj, ensure_ascii=False))
        for text in ("新しい本", "架空の一文目", "メモあり"):
            self.assertNotIn(text, err)  # 診断の標準エラーにも出さない

    def test_no_secret_value_in_source(self):
        src = ""
        for rel in (("api", "kindle_sync.py"), ("lib", "kindle", "cards_update.py")):
            with open(os.path.join(HERE, "..", *rel), encoding="utf-8") as f:
                src += f.read()
        for pat in (r"ghp_[A-Za-z0-9]{20,}", r"github_pat_[A-Za-z0-9_]{20,}", r"secret_[A-Za-z0-9]{20,}",
                    r"sk-ant-[A-Za-z0-9_-]{10,}", r"[0-9a-f]{32}"):
            self.assertIsNone(re.search(pat, src), pat)  # Notion の DB ID（32桁の16進）も書かない

    def test_vercel_json_has_kindle_sync_cron_once_a_day(self):
        with open(os.path.join(HERE, "..", "vercel.json")) as f:
            cfg = json.load(f)
        mine = [c["schedule"] for c in cfg["crons"] if c["path"] == "/api/kindle_sync"]
        self.assertEqual(mine, ["0 14 * * *"])  # K3 で足した。23:00〜23:59 JST（設計書_cards.md:33）


# ---------------------------------------------------------------- 入口
class FakeSocket:
    def __init__(self, data):
        self.data, self.sent = data, b""

    def makefile(self, mode, *a, **k):
        return io.BytesIO(self.data) if "r" in mode else self

    def write(self, b):
        self.sent += bytes(b)
        return len(b)

    def flush(self):
        pass

    def close(self):
        pass

    def sendall(self, data):
        self.sent += bytes(data)


class HandlerTest(unittest.TestCase):
    def request(self, method="GET", auth=None, path="/api/kindle_sync"):
        w = World(state={"last_synced_at": LAST})

        class H(kindle_sync.handler):
            env = dict(ENV)
            kindle_store_factory = staticmethod(lambda e: github_store.GitHubStore(
                e["GITHUB_PAT"], repo=w.kindle.repo, transport=w.kindle))
            cards_store_factory = staticmethod(lambda e: github_store.GitHubStore(
                e["GITHUB_PAT"], repo=w.cards.repo, transport=w.cards))
            notion_factory = staticmethod(lambda e: kindle_sync.Notion(NOTION, "d", opener=w.api, sleep=lambda s: None))
            claude_opener = w.api
            clock = staticmethod(lambda: NOW)

        H.mailer = w.mailer
        lines = ["%s %s HTTP/1.1" % (method, path), "Host: example.invalid"]
        if auth is not None:
            lines.append("Authorization: %s" % auth)
        sock = FakeSocket(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            H(sock, ("127.0.0.1", 0), None)
        head, _, body = sock.sent.partition(b"\r\n\r\n")
        return int(head.split()[1]), head.decode("latin-1"), body, out.getvalue(), w

    def test_get_with_dry_run_query_writes_nothing(self):
        status, head, body, log, w = self.request("GET", GOOD, "/api/kindle_sync?dry_run=1")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["result"], "dry-run")
        self.assertIn("Cache-Control: no-store", head)
        self.assertEqual((w.puts(), w.mailer.calls), ([], []))
        self.assertEqual(len(log.strip().splitlines()), 1)

    def test_get_without_query_runs_for_real(self):
        status, _, body, _, w = self.request("GET", GOOD)
        self.assertEqual((status, json.loads(body)["result"]), (200, "sent"))

    def test_unauthorized_with_dry_run_is_401(self):
        for auth in (None, "Bearer wrong", "Bearer \xe9"):
            with self.subTest(auth=auth):
                status, _, body, log, w = self.request("GET", auth, "/api/kindle_sync?dry_run=1")
                self.assertEqual(status, 401)
                self.assertEqual(json.loads(body)["result"], "unauthorized")
                self.assertEqual(w.log, [])
                self.assertIn("status=401 result=unauthorized", log)

    def test_other_methods_are_405_and_do_nothing(self):
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"):
            with self.subTest(method=method):
                status, head, body, log, w = self.request(method, GOOD)
                self.assertEqual(status, 405)
                self.assertIn("Allow: GET", head)
                self.assertEqual((w.log, w.mailer.calls), ([], []))

    def test_parse_query_reads_only_dry_run_and_full(self):
        self.assertEqual(kindle_sync.parse_query(""), (False, False))
        self.assertEqual(kindle_sync.parse_query("dry_run=1"), (True, False))
        self.assertEqual(kindle_sync.parse_query("full=true&dry_run=0"), (False, True))
        self.assertEqual(kindle_sync.parse_query("dry_run=&full=no&other=1"), (False, False))
        self.assertEqual(kindle_sync.parse_query("DRY_RUN=1"), (False, False))  # 名前は大文字小文字を区別する


if __name__ == "__main__":
    unittest.main()
