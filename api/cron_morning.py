"""Vercel serverless function: Vercel Cron calls this (GET /api/cron_morning). 受け口の中で
今日の問いを選び、`plans/<日付>.json` を GitHub の Contents API で書き、Gmail API で1通送る。
GitHub の workflow は起こさない（設計：.claude/flows/20261204_vercel-only-design/設計書_cards.md §3-1）。

段（設計書_cards.md:52-61）
  1 認証。通らなければ 401 で外を呼ばない
  2 `plans/<日付>.json` を読む。notice.state が claimed・sent・unknown なら送らず `already`
  3 今日の問いを選ぶ（scripts/lib.py の select_cards。カードの中身は Contents API で読んで引数で渡す）
  3.5 MAIL_SEND_ENABLED が `1` でなければ、何も書かず送らず `dry-run`
  3.6 問いが1つもなければ notice.state=nothing_due を書いて `nothing_due`（送らない）
  4 notice.state=claimed を sha 付きで書く。409・422 なら段2から読み直す（3回まで）
  5 Gmail API で1通
  6 notice.state を sent・unknown・failed で書く

守ること（試験は tests/test_cron_morning.py）
- `Authorization` は latin-1 で読み、`Bearer <CRON_SECRET>` と hmac.compare_digest で比べる。未設定・不一致は 401。
  GET 以外は 405（HEAD でも送らない）。
- 送る前に claimed を書く。claimed のまま終わった日は、次の回が `already` で送らない（二重送信より、送り損ねを選ぶ）。
- 送信の timeout は自動でやり直さず `unknown` にする（gmail_sender.SendUnknown）。
- 1回の要求につきログ1行（lib/cron_log.py）。外の API が失敗した回は upstream=<API>:<HTTP の番号> と
  reason=<誤りの種類> を足す（教訓：.claude/flows/20261102_exam-card-web.md:180）。
  鍵・問い・宛先・カードの題名は出さない。
- 鍵の値はコードに書かない。名前だけ：CRON_SECRET・GITHUB_PAT・GMAIL_CLIENT_ID・GMAIL_CLIENT_SECRET・
  GMAIL_REFRESH_TOKEN・MAIL_FROM・MAIL_TO。出題数は RECALL_LIMIT・RECALL_FILL_LIMIT・RECALL_RECENT_WINDOW。
"""
from __future__ import annotations

import hmac
import importlib.util
import json
import os
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler

# lib/（gmail_sender.py・cron_log.py・github_store.py）を読めるようにする。exam の api/exam.py と同じ書き方。
_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, "..", "lib"), os.path.join(_HERE, "lib")):  # 開発中の置き場と、配備のあとの置き場の両方
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

import cron_log  # noqa: E402
import github_store  # noqa: E402
import gmail_sender  # noqa: E402


def _load_card_lib():
    """scripts/lib.py（選び方の実体）を読む。根の lib/ フォルダと名前がぶつからないよう、ファイルから別名で読む。"""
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
PREFIX = "cards-morning"
SITE_URL = "https://mybrain-cards.vercel.app/"  # 設計書_cards.md:60（90.mybrain/cards/design/README.md:92）
BLOCKING = ("claimed", "sent", "unknown")  # 送らない印（cron_common.md §3）
MAX_TRIES = 3  # 409・422 のときの読み直し（設計書_cards.md:59）
DEFAULT_LIMIT = 1  # RECALL_LIMIT が空・不正のときの出題数。今の GitHub の道の既定と同じ（scripts/select_and_post.py:15）
REQUIRED_MAIL_ENV = (
    gmail_sender.ENV_CLIENT_ID,
    gmail_sender.ENV_CLIENT_SECRET,
    gmail_sender.ENV_REFRESH_TOKEN,
    "MAIL_FROM",
    "MAIL_TO",
)


def authorized(header, secret):
    """`Authorization` ヘッダーが `Bearer <secret>` と一致するか。secret がなければ必ず False。"""
    if not secret or not isinstance(header, str):
        return False
    # HTTP のヘッダーは ISO-8859-1 で読まれる。戻せない文字が混じるものは合わない扱いになる
    supplied = header.encode("latin-1", "replace")
    return hmac.compare_digest(supplied, ("Bearer %s" % secret).encode("utf-8"))


def recall_limit(env):
    """今日の出題数。RECALL_LIMIT（1以上の整数）。空・不正なら DEFAULT_LIMIT。"""
    try:
        n = int(str(env.get("RECALL_LIMIT", "")).strip())
    except ValueError:
        return DEFAULT_LIMIT
    return n if n >= 1 else DEFAULT_LIMIT


def load_cards_and_recent(store):
    """`mybrain-cards` の main の根から、カードの md（{ファイル名: 中身}）と recent_books.json の中身を読む。
    ファイルの一覧は Git Trees API で1回、中身は Contents API で1件ずつ（設計書_cards.md:56）。
    読めない・UTF-8 でない md は飛ばす（1枚のために問いを止めない）。"""
    files = {}
    for path, _sha in store.root_files():
        if not path.endswith(".md") or path.startswith("."):
            continue
        data, _ = store.read(path)
        if data is None:
            continue
        try:
            files[path] = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
    recent, _ = store.read("recent_books.json")
    # 無いときは空の文字列を渡す（None だと scripts/lib.py が配備の中の古いファイルを読むため）。空は「使わない」扱い
    return files, (recent.decode("utf-8", "replace") if recent is not None else "")


def select_questions(store, env):
    """今日の問いの一覧（空かもしれない）。選び方・出題数は今と同じ（scripts/lib.py の select_cards）。"""
    files, recent_json = load_cards_and_recent(store)
    cards = card_lib.load_all_cards(files=files)
    if not cards:
        return []
    picked = card_lib.select_cards(cards, limit=recall_limit(env), recent_json=recent_json)
    return [card_lib.build_question_entry(card, qtype, cards) for card, qtype in picked]


def _notice_state(plan):
    notice = plan.get("notice") if isinstance(plan, dict) else None
    return notice.get("state") if isinstance(notice, dict) else None


def _with_notice(plan, date, state, run_id, now, questions=None):
    """既存の計画の他の項目（見張りの印など）は残して、notice（と問い）だけを替えた新しい計画を返す。"""
    out = dict(plan) if isinstance(plan, dict) else {}
    out["date"] = date
    if questions is not None:
        out["questions"] = questions
    out["notice"] = {
        "state": state,
        "run_id": run_id,
        "at": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    return out


def mail_text(date):
    """件名と本文。問いは入れない（リンクだけ。設計書_cards.md:60）。"""
    return "想起テスト %s" % date, "今日の想起テストはこちら → %s\n" % SITE_URL


def _upstream(api, exc):
    """外の API の失敗を、ログに足す項目にする。値・本文は入れず、HTTP の番号と誤りの種類だけ。"""
    status = getattr(exc, "status", None)
    if status is None:
        found = re.search(r"\b([1-5]\d\d)\b", str(exc))  # gmail_sender の文に入る番号
        status = int(found.group(1)) if found else None
    return {"upstream": "%s:%s" % (api, status if status is not None else "none"),
            "reason": type(exc).__name__}


def _default_mailer(env, opener=None):
    def send(to, subject, body):
        kwargs = {"env": env}
        if opener is not None:
            kwargs["opener"] = opener
        return gmail_sender.send_mail(to, subject, body, **kwargs)
    return send


def run(authorization, env, now, store_factory=None, mailer=None):
    """(HTTP の番号, 応答の dict) を返し、結果を1行のログに出す。now はタイムゾーンつきの受けた時刻。"""
    def done(status, result, extra=None, **body):
        cron_log.log_line(PREFIX, status, result, now=now, extra=extra)
        obj = {"ok": status < 400, "result": result}
        obj.update(body)
        return status, obj

    # 1 認証（外を呼ぶ前）
    if not authorized(authorization, env.get("CRON_SECRET")):
        return done(401, "unauthorized")
    if not env.get("GITHUB_PAT"):
        return done(500, "server_not_configured")  # どの鍵かは出さない（設計書_cards.md:117）
    try:
        store = (store_factory or github_store.default_store_from_env)(env)
        return _morning(store, env, now, done, mailer or _default_mailer(env))
    except Exception as e:  # noqa: BLE001  例外の本文には値が混じりうるので、型の名前だけ
        return done(500, "internal_error", {"reason": type(e).__name__})


def _morning(store, env, now, done, mailer):
    date = now.astimezone(JST).date().isoformat()
    path = "plans/%s.json" % date
    run_id = uuid.uuid4().hex
    send_enabled = str(env.get("MAIL_SEND_ENABLED", "")).strip() == "1"
    questions = None  # 段3は1回だけ（読み直しのたびに選び直さない）

    for _ in range(MAX_TRIES):
        # 2 今日の計画を読む
        try:
            plan, sha = store.read_json(path)
        except github_store.StoreError as e:
            return done(502, "failed", _upstream("github", e))
        except ValueError:  # 壊れた JSON は上書きしない
            return done(502, "failed", {"reason": "plan_unreadable"})
        if plan is not None and not isinstance(plan, dict):
            return done(502, "failed", {"reason": "plan_unreadable"})
        if _notice_state(plan) in BLOCKING:
            return done(200, "already")

        # 3 今日の問いを選ぶ
        if questions is None:
            try:
                questions = select_questions(store, env)
            except github_store.StoreError as e:
                return done(502, "failed", _upstream("github", e))

        # 3.5 送る設定でなければ、何も書かず送らない
        if not send_enabled:
            return done(200, "dry-run", {"questions": len(questions)})

        # 3.6 今日出す問いがない（今の「今日出す問いがない」：scripts/select_and_post.py:368-370）
        if not questions:
            try:
                store.write_json(path, _with_notice(plan, date, "nothing_due", run_id, now), sha,
                                 "morning: nothing due %s" % date)
            except github_store.ConflictError:
                continue
            except github_store.StoreError as e:
                return done(502, "failed", _upstream("github", e))
            return done(200, "nothing_due", {"questions": 0})

        # 送る前に鍵が揃っているか（欠けているなら claimed を書かない）
        if any(not env.get(n) for n in REQUIRED_MAIL_ENV):
            return done(500, "server_not_configured")

        # 4 claimed を書く（取る）。ぶつかったら段2から読み直す
        try:
            claimed_plan = _with_notice(plan, date, "claimed", run_id, now, questions)
            claimed_sha = store.write_json(path, claimed_plan, sha, "morning: claim %s" % date)
        except github_store.ConflictError:
            continue
        except github_store.StoreError as e:
            return done(502, "failed", _upstream("github", e))
        return _send_and_record(store, path, date, env, now, done, mailer, run_id, claimed_sha, claimed_plan,
                                len(questions))

    return done(502, "failed", {"reason": "conflict"})  # 3回とも食い違った。送らない


def _send_and_record(store, path, date, env, now, done, mailer, run_id, sha, claimed_plan, count):
    # 5 Gmail で1通
    subject, body = mail_text(date)
    extra = {"questions": count}
    try:
        mailer(env["MAIL_TO"], subject, body)
        state, status = "sent", 200
    except gmail_sender.SendUnknown as e:  # GmailError の子なので先に受ける。届いたかは不明：やり直さない
        state, status = "unknown", 502
        extra.update(_upstream("gmail", e))
    except gmail_sender.GmailError as e:
        state, status = "failed", 502
        extra.update(_upstream("gmail", e))
    except Exception as e:  # noqa: BLE001
        state, status = "failed", 500
        extra["reason"] = type(e).__name__

    # 6 結果を書く（送り直さない）
    return _record_result(store, path, date, now, done, run_id, sha, claimed_plan, state, status, extra)


def _record_result(store, path, date, now, done, run_id, sha, plan, state, status, extra):
    """notice.state を結果に書く。最初は claimed を書いた版（plan・sha）の上に書き、ぶつかったら読み直して
    notice だけを書き直す（送り直さない）。書けなければ claimed のまま残る（次の回は `already`。二重送信を避ける）。"""
    message = "morning: %s %s" % (state, date)
    for attempt in range(MAX_TRIES):
        try:
            if attempt:  # 2回目から：他の書き込みが入ったので読み直す
                plan, sha = store.read_json(path)
                plan = plan if isinstance(plan, dict) else {}
            store.write_json(path, _with_notice(plan, date, state, run_id, now), sha, message)
            return done(status, state, extra)
        except github_store.ConflictError:
            continue
        except Exception as e:  # noqa: BLE001  書けなくても送った事実は変わらない。claimed のまま残す
            return done(status, state, dict(extra, notice_saved="0", notice_error=type(e).__name__))
    return done(status, state, dict(extra, notice_saved="0", notice_error="ConflictError"))


# ---------------------------------------------------------------- Vercel の入口

class handler(BaseHTTPRequestHandler):
    env = os.environ                                           # 試験で差し替える
    store_factory = None                                       # 試験で差し替える（None なら GITHUB_PAT から作る）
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
        status, obj = run(self.headers.get("Authorization"), self.env, self.clock(),
                          self.store_factory, self.mailer)
        self._send_json(status, obj)

    def _not_allowed(self):
        self._send_json(405, {"ok": False, "error": "method_not_allowed"}, {"Allow": "GET"})

    # HEAD で動かさないように、GET 以外は全部断る
    do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _not_allowed

    def log_message(self, fmt, *args):  # 標準の記録はアクセスの内容を出すので止める
        pass
