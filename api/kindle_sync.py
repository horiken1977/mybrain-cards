"""Vercel serverless function: Vercel Cron が呼ぶ（GET /api/kindle_sync）。Kindle 同期の受け口。
BookNotion（Notion）の増えたハイライトを `kindle-highlights` の md に反映し、cards のカードを更新し、
Gmail API で1通送る。GitHub の Actions は起こさない
（設計：.claude/flows/20261204_vercel-only-design/設計書_cards.md §5。`vercel.json` には足さない：K3 で足す）。

段（設計書_cards.md:78-106）
  1 読み：`kindle-highlights` の `.sync/state.json`・根の md の全部・語彙を Contents API で読む。
          前回の時刻（10分重ねる）から Notion を読み、本ごとの md を作る（`lib/kindle/highlights.py`）。
          タグの案は Claude API（新しい本だけ）。
  2 カード：増えたハイライトから cards のカードを更新し、新しいカードの下書きを Claude API で作る
          （`lib/kindle/cards_update.py`）。`mybrain-cards` の main のカードの md と `recent_books.json` を読む。
  （ここまでが読みと計画。ここまでに外へ書かない）
  → `state.json` の `pending` に増えた分を書く → カード・md を書く（Contents API・sha 付き）
  3 メール：`pending` から件名と本文を作り、cron_common.md §3 の順で送る：
          ① `notice` を `claimed` にして書く → ② Gmail API で1通 → ③ `notice` を `sent`・`unknown`・`failed` にする。
          最後に `state.json` の前回の時刻を、段1の前に取った開始の時刻で書く。

クエリは `dry_run` と `full` の2つだけ（フロー Q4）。CRON_SECRET の認証を通ったあとにだけ読む。
`MAIL_SEND_ENABLED` が `1` でないとき、または `dry_run` が付いているときは、読みと計画まで進めて何も書かず・送らず、
`result=dry-run` で返す（Notion と Claude には聞く。本の数・新しいカードの数がわかる）。

書く順番（落ちたときに戻れるようにするため）
- `pending`（増えた分）を先に書く。メールが落ちても次の回が取り戻す。
- カード → 本の md の順に書く。カードを先に書くのは、md を先に書いてカードが落ちると、次の回は md に変わりがなく
  「増えた分」が見つからず、新しいカードが作られないため（カードを先に書けば、md が落ちても次の回は同じ範囲から読み直し、
  すでにあるカードは作り直さない）。
- 前回の時刻は最後に書く。途中で落ちたら進めない（次の回が同じ範囲から読み直す。md の行は増えない）。
- `state.json` は最大4回書く（pending → claimed → 結果と pending の片付け → 前回の時刻）。2回目からは直前の PUT の
  応答の sha で書く。409：pending・前回の時刻は読み直して足し直し1回だけやり直す（それでも409なら `conflict`）。
  claimed が409なら送らず `skipped`。結果が409なら読み直して結果だけ書き直す（送り直さない）。
- `unknown`（送れたか分からない）は自動でやり直さない：その回の項目を `pending` から `pending_unknown` に移し、
  本人が見て消すか戻す。

守ること（試験は tests/test_kindle_sync.py）
- `Authorization` は latin-1 で読み、`Bearer <CRON_SECRET>` と hmac.compare_digest で比べる。未設定・不一致は 401。
  GET 以外は 405（HEAD でも動かさない）。
- 1回の要求につきログ1行（lib/cron_log.py）：`kindle-sync: … result=… books=<本の数> cards=<新しいカードの数>`。
  外の API が失敗した回は upstream=<API>:<HTTP の番号> と reason=<誤りの種類> を足す
  （教訓：.claude/flows/20261102_exam-card-web.md:180）。鍵・本の題名・ハイライト・宛先は出さない。
- `books` は今回の差分で新しいハイライトかメモの更新があった本の数（GitHub の実行の
  「books with new highlights/memos」と同じ）。`cards` は今回作った新しいカードの数。
- 鍵の値はコードに書かない。名前だけ：CRON_SECRET・GITHUB_PAT・NOTION_TOKEN・NOTION_DB_ID・ANTHROPIC_API_KEY・
  GMAIL_CLIENT_ID・GMAIL_CLIENT_SECRET・GMAIL_REFRESH_TOKEN・MAIL_FROM・MAIL_TO・MAIL_SEND_ENABLED。
"""
from __future__ import annotations

import hmac
import importlib.util
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler

# lib/（gmail_sender.py・cron_log.py・github_store.py・kindle/）を読めるようにする。api/cron_morning.py と同じ書き方。
_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, "..", "lib"), os.path.join(_HERE, "lib")):  # 開発中の置き場と、配備のあとの置き場の両方
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

import cron_log  # noqa: E402
import github_store  # noqa: E402
import gmail_sender  # noqa: E402
from kindle import cards_update, highlights, mail, tags  # noqa: E402


def _load_card_lib():
    """scripts/lib.py（カードの読み方の実体）を読む。根の lib/ フォルダと名前がぶつからないよう、ファイルから別名で読む。"""
    for base in (os.path.join(_HERE, "..", "scripts"), os.path.join(_HERE, "scripts")):
        path = os.path.join(base, "lib.py")
        if os.path.isfile(path):
            spec = importlib.util.spec_from_file_location("cards_select_lib", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise ImportError("scripts/lib.py が見つからない")


card_lib = _load_card_lib()

JST = timezone(timedelta(hours=9))
PREFIX = "kindle-sync"
KINDLE_REPO = "horiken1977/kindle-highlights"  # 90.mybrain/raw/kindle の origin
STATE_PATH = ".sync/state.json"  # 90.mybrain/raw/kindle/.sync/sync.py:42
VOCAB_PATH = ".sync/tags_vocab.txt"  # 90.mybrain/raw/kindle/.sync/sync.py:44
NOTION_VERSION = "2022-06-28"  # 90.mybrain/raw/kindle/.sync/sync.py:51
BLOCKING = ("claimed", "sent", "unknown")  # 送らない印（cron_common.md §3）
TRUTHY = ("1", "true", "yes", "on")
FOOTER = ("※ Vercel（mybrain-cards）から自動送信。"
          "前回の実行以降に Notion に増えたハイライトを送っています。")  # 元の ACTIONS_FOOTER の送り元だけ替えた
READ_WORKERS = 8  # md を Contents API で読むときの同時の数（試験は 1）
TIME_BUDGET = 270  # 秒。関数の時間（300秒：cron_common.md §4）から余裕を引いた、読みと計画に使える時間
RESERVE = 40  # 秒。書き込みとメールのために、読みと計画の時間から残しておく
REQUIRED_MAIL_ENV = (
    gmail_sender.ENV_CLIENT_ID,
    gmail_sender.ENV_CLIENT_SECRET,
    gmail_sender.ENV_REFRESH_TOKEN,
    "MAIL_FROM",
    "MAIL_TO",
)
REQUIRED_ENV = ("GITHUB_PAT", "NOTION_TOKEN", "NOTION_DB_ID", "ANTHROPIC_API_KEY")


def authorized(header, secret):
    """`Authorization` ヘッダーが `Bearer <secret>` と一致するか。secret がなければ必ず False。"""
    if not secret or not isinstance(header, str):
        return False
    supplied = header.encode("latin-1", "replace")  # HTTP のヘッダーは ISO-8859-1 で読まれる
    return hmac.compare_digest(supplied, ("Bearer %s" % secret).encode("utf-8"))


def parse_query(raw_query):
    """(dry_run, full)。読むのはこの2つだけ（ほかの指定は無視する）。"""
    q = urllib.parse.parse_qs(raw_query or "", keep_blank_values=True)

    def flag(name):
        return any(v.strip().lower() in TRUTHY for v in q.get(name, []))

    return flag("dry_run"), flag("full")


# ---------------------------------------------------------------- Notion
class NotionError(Exception):
    """Notion の失敗。status は HTTP の番号（通信の失敗は None）。本文は入れない。"""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class Notion:
    """元 `sync.py` の `notion`・`query_pages`・`page_blocks`（標準ライブラリだけ）。opener・sleep は試験で替える。"""

    def __init__(self, token, db_id, opener=None, sleep=time.sleep, timeout=30):
        self._token = token  # 値は表示しない
        self.db_id = db_id
        self._opener = opener or urllib.request.urlopen
        self._sleep = sleep
        self._timeout = timeout

    def call(self, method, path, body=None):
        url = "https://api.notion.com/v1/" + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        for attempt in range(5):
            req = urllib.request.Request(url, data=data, method=method, headers={
                "Authorization": "Bearer %s" % self._token,
                "Notion-Version": NOTION_VERSION,
                "Content-Type": "application/json",
            })
            try:
                with self._opener(req, timeout=self._timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and attempt < 4:
                    try:
                        wait = float(e.headers.get("Retry-After", 2 ** attempt))
                    except (TypeError, ValueError, AttributeError):
                        wait = 2 ** attempt
                    self._sleep(min(wait, 10))
                    continue
                raise NotionError("Notion が %d を返した" % e.code, status=e.code) from None
            except (OSError, ValueError) as e:  # 通信の失敗・JSON の誤り
                raise NotionError("Notion を呼べない（%s）" % type(e).__name__) from None
        raise NotionError("Notion を呼べない")  # 到達しない

    def query_pages(self, since):
        body = {"page_size": 100, "sorts": [{"timestamp": "created_time", "direction": "ascending"}]}
        if since:
            body["filter"] = {"timestamp": "last_edited_time",
                              "last_edited_time": {"on_or_after": since.isoformat()}}
        pages, cursor = [], None
        while True:
            if cursor:
                body["start_cursor"] = cursor
            data = self.call("POST", "databases/%s/query" % self.db_id, body)
            pages += data["results"]
            if not data.get("has_more"):
                return pages
            cursor = data["next_cursor"]

    def page_blocks(self, page_id):
        blocks, cursor = [], None
        while True:
            path = "blocks/%s/children?page_size=100" % page_id + ("&start_cursor=%s" % cursor if cursor else "")
            data = self.call("GET", path)
            blocks += data["results"]
            if not data.get("has_more"):
                return blocks
            cursor = data["next_cursor"]


# ---------------------------------------------------------------- 保存先の読み
def _read_all(store, names, strict, workers):
    """{名前: (文字列, sha)}。無いものは入らない。strict なら、空の中身（1MB を超えると Contents API は空で返す）は
    読めなかったものとして StoreError にする。strict でなければ、読めない（空・UTF-8 でない）ものは飛ばす。"""
    def one(name):
        data, sha = store.read(name)
        if data is None:
            return name, None
        if strict and not data:
            raise github_store.StoreError("中身が空で返った（大きすぎる可能性）：読めない", status=None)
        try:
            return name, (data.decode("utf-8"), sha)
        except UnicodeDecodeError:
            if strict:
                raise
            return name, None

    if workers <= 1 or len(names) <= 1:
        results = [one(n) for n in names]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(one, names))
    return {n: v for n, v in results if v is not None}


def _md_names(store):
    return [p for p, _sha in store.root_files() if p.endswith(".md") and not p.startswith(".")]


def _load_state(store):
    """(state の dict, sha)。無ければ ({}, None)。壊れていれば ValueError（上書きしない）。"""
    state, sha = store.read_json(STATE_PATH)
    if state is None:
        return {}, None
    if not isinstance(state, dict):
        raise ValueError("state.json が辞書ではない")
    return state, sha


def _update_state(store, state, sha, mutate, message, retry=True):
    """`mutate(state)`（新しい state を返す。何度呼んでもよい形）を書く。戻りは (書いた state, 新しい sha)。
    409・422 のときは、retry なら読み直して mutate を当て直し、1回だけやり直す。それでもなら ConflictError。"""
    new = mutate(json.loads(json.dumps(state)))
    try:
        return new, store.write_json(STATE_PATH, new, sha, message)
    except github_store.ConflictError:
        if not retry:
            raise
    state, sha = _load_state(store)
    new = mutate(json.loads(json.dumps(state)))
    return new, store.write_json(STATE_PATH, new, sha, message)


# ---------------------------------------------------------------- pending（送り損ねの取り戻し）
def _empty_cards_report():
    return {"new_cards": [], "memo_updated": [], "needs_check": [], "swap_candidates": [], "error": ""}


def _hl_id(entry):
    return (entry["file"], entry["kind"], highlights.hl_key(entry["h"]))


def merge_pending(pending, changes, report, first_run):
    """今の `pending` に、今回増えた分を足した新しい `pending`。同じハイライトの鍵は2度足さない。
    `changes` は `plan_book` の `change` の一覧、`report` は段2の `cards_report`。"""
    out = json.loads(json.dumps(pending)) if isinstance(pending, dict) else {}
    out.setdefault("first_run", False)
    out["first_run"] = bool(out["first_run"] or first_run)
    out.setdefault("highlights", [])
    cards = out.setdefault("cards", _empty_cards_report())
    for key in _empty_cards_report():
        cards.setdefault(key, "" if key == "error" else [])
    have = {_hl_id(e) for e in out["highlights"]}
    for c in changes:
        for kind, items in (("new", c["new"]), ("memo", c["memo_updates"])):
            for h in items:
                entry = {"book": c["title"], "file": c["file"], "kind": kind, "h": h}
                if _hl_id(entry) not in have:
                    have.add(_hl_id(entry))
                    out["highlights"].append(entry)
    for key, ident in (("new_cards", lambda x: (x["title"], x["book"])),
                       ("memo_updated", lambda x: (x["title"], x["loc"])),
                       ("needs_check", lambda x: (x["title"], x["reason"])),
                       ("swap_candidates", lambda x: (x["book"], x["loc"]))):
        seen = {ident(x) for x in cards[key]}
        for x in report.get(key, []):
            if ident(x) not in seen:
                seen.add(ident(x))
                cards[key].append(x)
    if report.get("error"):
        errors = [e for e in cards["error"].split(" ／ ") if e]
        for e in report["error"].split(" ／ "):
            if e and e not in errors:
                errors.append(e)
        cards["error"] = " ／ ".join(errors)
    return out


def pending_changes(pending):
    """`pending` の highlights を本ごとにまとめた、`build_mail` に渡す形の一覧（`plan_book` の `change` と同じ形）。"""
    by_file = {}
    for e in (pending or {}).get("highlights", []):
        c = by_file.setdefault(e["file"], {"title": e["book"], "file": e["file"], "new": [], "memo_updates": []})
        c["new" if e["kind"] == "new" else "memo_updates"].append(e["h"])
    return list(by_file.values())


def should_send(changes, cards_report):
    """送るか。元 `send_deferred_mail`：変わりも、カードの失敗・新カード・メモ反映もなければ送らない。"""
    return bool(changes) or bool(cards_report.get("error") or cards_report.get("new_cards")
                                 or cards_report.get("memo_updated"))


# ---------------------------------------------------------------- 本体
def _upstream(api, exc):
    """外の API の失敗を、ログに足す項目にする。値・本文は入れず、HTTP の番号と誤りの種類だけ。"""
    status = getattr(exc, "status", None)
    if status is None:
        found = re.search(r"\b([1-5]\d\d)\b", str(exc))  # gmail_sender の文に入る番号
        status = int(found.group(1)) if found else None
    return {"upstream": "%s:%s" % (api, status if status is not None else "none"), "reason": type(exc).__name__}


def _default_mailer(env, opener=None):
    def send(to, subject, body):
        kwargs = {"env": env}
        if opener is not None:
            kwargs["opener"] = opener
        return gmail_sender.send_mail(to, subject, body, **kwargs)
    return send


def _log(message):
    """診断の1行（標準エラー）。本の題名・ハイライト・鍵は渡さない。"""
    print("kindle-sync: %s" % message, file=sys.stderr)


def run(authorization, query, env, now, kindle_store_factory=None, cards_store_factory=None,
        notion_factory=None, claude_opener=None, mailer=None, clock=time.monotonic):
    """(HTTP の番号, 応答の dict) を返し、結果を1行のログに出す。now はタイムゾーンつきの受けた時刻。
    query は URL の `?` のあとの文字列（認証のあとにだけ読む）。"""
    counts = {}  # books・cards（わかったあとのログの行に付ける）

    def done(status, result, extra=None, **body):
        line_extra = dict(counts)
        line_extra.update(extra or {})
        cron_log.log_line(PREFIX, status, result, now=now, extra=line_extra)
        obj = {"ok": status < 400, "result": result}
        obj.update(counts)
        obj.update(body)
        return status, obj

    # 1 認証（外を呼ぶ前）
    if not authorized(authorization, env.get("CRON_SECRET")):
        return done(401, "unauthorized")
    dry_requested, full = parse_query(query)
    if any(not env.get(n) for n in REQUIRED_ENV):
        return done(500, "server_not_configured")  # どの鍵かは出さない（設計書_cards.md:117）
    send_enabled = str(env.get("MAIL_SEND_ENABLED", "")).strip() == "1"
    dry = dry_requested or not send_enabled
    if not dry and any(not env.get(n) for n in REQUIRED_MAIL_ENV):
        return done(500, "server_not_configured")  # 書く前に（pending を書いてから気づかない）
    try:
        kindle_store = (kindle_store_factory or _default_kindle_store)(env)
        cards_store = (cards_store_factory or github_store.default_store_from_env)(env)
        notion = (notion_factory or _default_notion)(env)
        return _sync(env, now, dry, full, kindle_store, cards_store, notion, claude_opener,
                     mailer or _default_mailer(env), clock, done, counts)
    except github_store.StoreError as e:
        return done(502, "failed", _upstream("github", e))
    except NotionError as e:
        return done(502, "failed", _upstream("notion", e))
    except Exception as e:  # noqa: BLE001  例外の本文には値が混じりうるので、型の名前だけ
        return done(500, "internal_error", {"reason": type(e).__name__})


def _default_kindle_store(env):
    return github_store.GitHubStore(env.get("GITHUB_PAT"), repo=KINDLE_REPO)


def _default_notion(env):
    return Notion(env["NOTION_TOKEN"], env["NOTION_DB_ID"])


def _sync(env, now, dry, full, kstore, cstore, notion, claude_opener, mailer, clock, done, counts):
    started = now.astimezone(timezone.utc).replace(microsecond=0)  # 段1の前に取る（取りこぼさないため）
    today = now.astimezone(JST).date()
    jst_day = today.isoformat()
    deadline = clock() + TIME_BUDGET

    def time_left():
        return deadline - clock() - RESERVE

    # 1 読み：state・語彙・本の md
    try:
        state, state_sha = _load_state(kstore)
    except ValueError:  # 壊れた JSON は上書きしない
        return done(502, "failed", {"reason": "state_unreadable"})
    first_run = "last_synced_at" not in state
    notice = state.get("notice") if isinstance(state.get("notice"), dict) else {}
    if not dry and notice.get("date") == jst_day and notice.get("state") in BLOCKING:
        return done(200, "already")  # 今日の知らせはもう取られている（送らない）

    vocab_bytes, _ = kstore.read(VOCAB_PATH)
    vocab_text = vocab_bytes.decode("utf-8", "replace") if vocab_bytes else ""
    md_names = _md_names(kstore)
    texts = _read_all(kstore, md_names, strict=True, workers=READ_WORKERS)  # {ファイル名: (文字列, sha)}

    since = None
    if not (full or first_run):
        try:
            since = datetime.fromisoformat(state["last_synced_at"]) - highlights.OVERLAP
        except (TypeError, ValueError):
            since = None  # 読めない時刻は全件を読む（md の行は増えない）
    pages = notion.query_pages(since)
    groups = highlights.group_pages(pages)
    if since and groups:  # 編集された題の兄弟のページを足して、束ねを完全にする
        groups = highlights.group_pages(pages, all_pages=notion.query_pages(None))

    files = highlights.existing_files(md_names)
    api_key = env["ANTHROPIC_API_KEY"]

    def suggest(title, author, hls):
        if time_left() <= 0:
            return []
        return tags.book_tags(title, author, hls, vocab_text, api_key, opener=claude_opener)

    changes, md_writes, texts_after = [], {}, {n: t for n, (t, _s) in texts.items()}
    for key, g in sorted(groups.items()):
        if time_left() <= 0:  # 途中で止めて何も書かない。次の回が同じ範囲から読み直す
            return done(504, "failed", {"reason": "time_budget"})
        filename = files.get(key, key + ".md")
        existing = texts[filename][0] if filename in texts else None
        blocks = [notion.page_blocks(p["id"]) for p in g["pages"]]
        plan = highlights.plan_book(g["title"], g["pages"], blocks, existing, suggest_tags=suggest,
                                    today=today, filename=filename)
        if plan is None:
            continue
        if plan["write"]:
            md_writes[filename] = (plan["content"], texts[filename][1] if filename in texts else None)
            texts_after[filename] = plan["content"]
        if plan["change"]:
            changes.append(plan["change"])
    counts["books"] = len(changes)

    # 2 カード：増えたハイライトからカードを更新する
    card_files = _read_all(cstore, [p for p, _s in cstore.root_files()
                                    if p.endswith(".md") and not p.startswith(".")], strict=False,
                           workers=READ_WORKERS)
    recent_bytes, recent_sha = cstore.read("recent_books.json")
    raw = highlights.load_raw(texts_after)
    changed = {highlights.nfc(c["file"]): c for c in changes if c.get("file")}
    card_writes, report, recent = cards_update.update_cards(
        card_lib, {n: t for n, (t, _s) in card_files.items()}, raw, changed, texts_after, today,
        ask=cards_update.claude_ask(api_key, opener=claude_opener), log=_log, time_left=time_left)
    counts["cards"] = len(report["new_cards"])
    claude_extra = ({"upstream": "anthropic:%s" % report.get("error_status", "none"), "reason": "ClaudeError"}
                    if report.get("error") else {})
    body = {"md": len(md_writes), "card_files": len(card_writes)}

    # 書く予定を返す（dry-run はここまで。何も書かず、送らない）
    if dry:
        return done(200, "dry-run", claude_extra, **body)

    # pending：増えた分を、書き込みより先に書く
    def add_pending(s):
        s["pending"] = merge_pending(s.get("pending"), changes, report, first_run)
        return s

    try:
        if changes or report["new_cards"] or report["memo_updated"] or report["error"]:
            state, state_sha = _update_state(kstore, state, state_sha, add_pending, "sync: pending %s" % jst_day)
        # カード → md の順に書く
        for name, text in sorted(card_writes.items()):
            cstore.write(name, text.encode("utf-8"), card_files[name][1] if name in card_files else None,
                         "kindle: Kindle の更新をカードに反映 %s" % jst_day)
        recent_text = json.dumps(recent, ensure_ascii=False, indent=1) + "\n"
        if recent_bytes is None or recent_bytes.decode("utf-8", "replace") != recent_text:
            cstore.write("recent_books.json", recent_text.encode("utf-8"), recent_sha,
                         "kindle: 直近の本の一覧 %s" % jst_day)
        for name, (text, sha) in sorted(md_writes.items()):
            kstore.write(name, text.encode("utf-8"), sha, "sync: Kindle highlights %s" % jst_day)
    except github_store.ConflictError as e:  # 書き込みがぶつかった。書き直さず止める（前回の時刻は進めない）
        return done(502, "failed", dict(claude_extra, **_upstream("github", e)), **body)
    except github_store.StoreError as e:
        return done(502, "failed", dict(claude_extra, **_upstream("github", e)), **body)

    # 3 メール
    pending = state.get("pending") if isinstance(state.get("pending"), dict) else {}
    p_changes = pending_changes(pending)
    p_cards = pending.get("cards") or _empty_cards_report()

    def finish(mutate, result, status, extra, retry=True):
        """前回の時刻（と pending の片付け）を書いて返す。書けなければ前回の時刻を進めずに conflict。"""
        try:
            _update_state(kstore, state_now[0], state_now[1], mutate, "sync: state %s" % jst_day, retry=retry)
        except github_store.ConflictError as e:
            return done(409, "conflict", dict(extra, **_upstream("github", e)), **body)
        except github_store.StoreError as e:
            return done(502, "failed", dict(extra, **_upstream("github", e)), **body)
        return done(status, result, extra, **body)

    state_now = [state, state_sha]  # 最後に書いた state と sha（直前の PUT の応答の sha で次を書く）

    def mark_advanced(s):
        s["last_synced_at"] = started.isoformat()
        return s

    if not should_send(p_changes, p_cards):
        def clear(s):
            s.pop("pending", None)
            return mark_advanced(s)
        return finish(clear, "nothing_new", 200, claude_extra)

    run_id = uuid.uuid4().hex
    at = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def set_notice(value):
        def mutate(s):
            s["notice"] = {"date": jst_day, "state": value, "run_id": run_id, "at": at}
            return s
        return mutate

    # ① 取る（claimed）。409 ならほかの起動が取ったとみて、送らない
    try:
        state_now[0], state_now[1] = _update_state(kstore, state_now[0], state_now[1], set_notice("claimed"),
                                                   "sync: claim %s" % jst_day, retry=False)
    except github_store.ConflictError:
        return done(200, "skipped", claude_extra, **body)
    except github_store.StoreError as e:
        return done(502, "failed", dict(claude_extra, **_upstream("github", e)), **body)

    # ② 送る
    subject, text = mail.build_mail(p_changes, bool(pending.get("first_run")), p_cards,
                                    now=now.astimezone(JST), footer=FOOTER)
    extra = dict(claude_extra)
    try:
        mailer(env["MAIL_TO"], subject, text)
        outcome, status = "sent", 200
    except gmail_sender.SendUnknown as e:  # 届いたかは不明：やり直さない
        outcome, status = "unknown", 502
        extra.update(_upstream("gmail", e))
    except gmail_sender.GmailError as e:
        outcome, status = "failed", 502
        extra.update(_upstream("gmail", e))
    except Exception as e:  # noqa: BLE001
        outcome, status = "failed", 500
        extra["reason"] = type(e).__name__

    # ③ 結果（送り直さない）。pending の片付けも同じ書き込みで行う
    def record(s):
        s = set_notice(outcome)(s)
        if outcome == "sent":
            s.pop("pending", None)
        elif outcome == "unknown":  # 次の回からは送らない。本人が見て消すか戻す
            moved = s.pop("pending", None)
            if moved:
                s.setdefault("pending_unknown", []).append({"date": jst_day, "run_id": run_id, "pending": moved})
        return s  # failed は pending を残す（次の回が新しい分と合わせて送る）

    notice_error = None
    for attempt in range(3):
        try:
            fresh = state_now[0] if attempt == 0 else _load_state(kstore)[0]
            sha = state_now[1] if attempt == 0 else _load_state(kstore)[1]
            state_now[0] = record(json.loads(json.dumps(fresh)))
            state_now[1] = kstore.write_json(STATE_PATH, state_now[0], sha, "sync: %s %s" % (outcome, jst_day))
            notice_error = None
            break
        except github_store.ConflictError:
            notice_error = "ConflictError"
            continue
        except Exception as e:  # noqa: BLE001  書けなくても送った事実は変わらない。claimed のまま残す
            notice_error = type(e).__name__
            break
    if notice_error:
        extra.update({"notice_saved": "0", "notice_error": notice_error})
        # 結果が書けなかった回は前回の時刻も進めない（pending が残っていて、次の回は notice の claimed で止まる）
        return done(status, outcome, extra, **body)

    # 前回の時刻（最後）
    return finish(mark_advanced, outcome, status, extra)


# ---------------------------------------------------------------- Vercel の入口

class handler(BaseHTTPRequestHandler):
    env = os.environ                                           # 試験で差し替える
    kindle_store_factory = None                                # 試験で差し替える（None なら GITHUB_PAT から作る）
    cards_store_factory = None                                 # 同上
    notion_factory = None                                      # 同上（None なら NOTION_TOKEN・NOTION_DB_ID から）
    claude_opener = None                                       # 同上（None なら urllib.request.urlopen）
    mailer = None                                              # 試験で差し替える（None なら Gmail API）
    clock = staticmethod(lambda: datetime.now(timezone.utc))   # 試験で差し替える

    def _send_json(self, status, obj, extra=None):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):  # Vercel Cron は GET で呼ぶ
        query = urllib.parse.urlsplit(self.path).query
        status, obj = run(self.headers.get("Authorization"), query, self.env, self.clock(),
                          self.kindle_store_factory, self.cards_store_factory, self.notion_factory,
                          self.claude_opener, self.mailer)
        self._send_json(status, obj)

    def _not_allowed(self):
        self._send_json(405, {"ok": False, "error": "method_not_allowed"}, {"Allow": "GET"})

    # HEAD で動かさないように、GET 以外は全部断る
    do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _not_allowed

    def log_message(self, fmt, *args):  # 標準の記録はアクセスの内容を出すので止める
        pass
