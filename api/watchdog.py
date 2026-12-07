"""cards の見張り（Vercel Cron → `GET /api/watchdog`）。設計：設計書_cards.md §4・§6。

今朝（JST）の想起テストの知らせが「送られた」と言えるかを `plans/<日付>.json` の印で確かめ、
言えなければ Gmail API で見張りの知らせを1通だけ送る。GitHub の `watchdog.yml`（Issue を探す形）の代わり。

見るもの
- `notice.state` が `sent`・`nothing_due` なら何もしない（`result=ok`）。
- それ以外（`claimed`・`unknown`・`failed`・印なし・その日の計画がない）は知らせる。計画がないのは、朝の受け口が動かなかったとみなす。
- 二重に知らせない：同じ計画に `watchdog.state` を持つ（cron_common.md §3 の claimed の印）。
  取る（claimed を sha 付きで書く）→ 送る → 結果（sent・unknown・failed）を書く。`claimed`・`sent`・`unknown` が既にあれば送らない（`result=already`）。
  409・422 は読み直して最初から（3回まで）。計画がないときは `watchdog` だけで新しく作る（朝の受け口は `notice.state` がなければ今までどおり送る）。
- `MAIL_SEND_ENABLED` が `1` でなければ何もしない（読まない・書かない・送らない。`result=dry-run`）。
- 結果の書き込みが競合したら、読み直して結果だけを書き直す（送り直さない）。書けなくても、送ったことは変わらない。

守ること（試験は `tests/test_api_watchdog.py`）
- 認証：GET だけ受ける。`Authorization` を latin-1 で読み、`Bearer <CRON_SECRET>` と `hmac.compare_digest` で比べる。
  未設定・不一致は、外（GitHub・Gmail）を呼ぶ前に 401。GET 以外は 405。
- 1回の要求につきログ1行（`lib/cron_log.py`。頭は `cards-watchdog`）。HTTP の番号と誤りの種類を最初から出す
  （外の API を呼ぶ所の教訓：`.claude/flows/20261102_exam-card-web.md:180`）。
  メールの本文・宛先・鍵・どの鍵が欠けているかは、ログにも応答にも出さない。
- メールの件名は日付だけ、本文は日付と state だけ。state は決まった名前以外なら `other`。
- 送信は自動でやり直さない（`SendUnknown` は `unknown` と記録する）。

環境変数（名前だけ）：CRON_SECRET・MAIL_SEND_ENABLED・GITHUB_PAT（Contents の write）・
GMAIL_CLIENT_ID・GMAIL_CLIENT_SECRET・GMAIL_REFRESH_TOKEN・MAIL_FROM・MAIL_TO。
"""
from __future__ import annotations

import hmac
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, "..", "lib"), os.path.join(_HERE, "lib")):  # 開発中の置き場と、配備のあとの置き場の両方
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

import cron_log  # noqa: E402
import github_store as gst  # noqa: E402
import gmail_sender  # noqa: E402

PREFIX = "cards-watchdog"
JST = timezone(timedelta(hours=9))
MAX_ATTEMPTS = 3

DONE_STATES = ("sent", "nothing_due")  # notice.state がこれなら、見張りは知らせない
SKIP_STATES = ("claimed", "sent", "unknown")  # watchdog.state がこれなら、もう知らせた（または知らせ中・不明）
KNOWN_STATES = ("claimed", "sent", "unknown", "failed", "nothing_due")  # メールとログに出してよい state の名前

REQUIRED_ENV = (
    gst.ENV_TOKEN,
    gmail_sender.ENV_CLIENT_ID,
    gmail_sender.ENV_CLIENT_SECRET,
    gmail_sender.ENV_REFRESH_TOKEN,
    "MAIL_FROM",
    "MAIL_TO",
)

_HTTP_NUMBER = re.compile(r"\b([1-5]\d\d)\b")


def authorized(header, secret):
    """`Authorization` ヘッダーが `Bearer <secret>` と一致するか。secret がなければ必ず False。"""
    if not secret or not isinstance(header, str):
        return False
    # HTTP のヘッダーは ISO-8859-1 で読まれる。戻せない文字が混じるものは合わない扱いになる
    supplied = header.encode("latin-1", "replace")
    return hmac.compare_digest(supplied, ("Bearer %s" % secret).encode("utf-8"))


def _state_name(value):
    """メール・ログに出す state の名前。決まった名前以外は `other`、なければ `none`。"""
    if value is None:
        return "none"
    return value if isinstance(value, str) and value in KNOWN_STATES else "other"


def _state_of(plan, key):
    section = plan.get(key) if isinstance(plan, dict) else None
    state = section.get("state") if isinstance(section, dict) else None
    return state if isinstance(state, str) else None


def _stamp(state, now):
    return {"state": state, "at": now.astimezone(JST).isoformat(timespec="seconds")}


def _gmail_detail(error):
    """GmailError の文から、HTTP の番号と、どの段（token の取得か送信か）かを取り出す。文そのものは出さない。"""
    message = str(error)
    found = _HTTP_NUMBER.search(message)
    return {
        "gmail_status": found.group(1) if found else None,
        "where": "token" if "token" in message.lower() else "send",
    }


def _mail(day, notice_state):
    subject = "見張り：今朝（%s）の想起テストの知らせが届いていない" % day
    body = "日付：%s\nstate：%s\n" % (day, _state_name(notice_state))
    return subject, body


def _write_result(store, path, plan, sha, state, now):
    """結果（sent・unknown・failed）を `watchdog` に書く。書けたら None、書けなければ理由の名前を返す。

    最初は claimed を書いた直後の中身と sha で書く。競合したら読み直して結果だけを書き直す（送り直さない）。"""
    current, current_sha = plan, sha
    for attempt in range(MAX_ATTEMPTS):
        if attempt:
            try:
                current, current_sha = store.read_json(path)
            except gst.StoreError as e:
                return "read_%s" % (e.status if e.status is not None else "error")
            except ValueError:
                return "bad_json"
            if current is not None and not isinstance(current, dict):
                return "not_object"
        updated = dict(current or {})
        updated["watchdog"] = _stamp(state, now)
        try:
            store.write_json(path, updated, current_sha, "watchdog: %s %s" % (state, path))
            return None
        except gst.ConflictError:
            continue
        except gst.StoreError as e:
            return "write_%s" % (e.status if e.status is not None else "error")
    return "conflict"


def _watch(env, store, send, now, day, done):
    path = "plans/%s.json" % day
    claimed_plan = claimed_sha = notice_state = None
    for _ in range(MAX_ATTEMPTS):
        plan, sha = store.read_json(path)
        if plan is not None and not isinstance(plan, dict):
            return done(500, "internal_error", "internal_error", reason="PlanNotObject")
        notice_state = _state_of(plan, "notice")
        if notice_state in DONE_STATES:
            return done(200, "ok", notice=_state_name(notice_state))
        watchdog_state = _state_of(plan, "watchdog")
        if watchdog_state in SKIP_STATES:
            return done(200, "already", notice=_state_name(notice_state), watchdog=_state_name(watchdog_state))
        claimed_plan = dict(plan or {})
        claimed_plan["watchdog"] = _stamp("claimed", now)
        try:  # 1. 取る：送る前に claimed を書く（sha 付き。計画がなければ sha なしで作る）
            claimed_sha = store.write_json(path, claimed_plan, sha, "watchdog: claimed %s" % path)
            break
        except gst.ConflictError:
            continue  # 先に別の回が書いた。読み直して最初から
    else:
        return done(409, "alert_failed", "conflict", reason="conflict", notice=_state_name(notice_state))

    subject, body = _mail(day, notice_state)
    extra = {"notice": _state_name(notice_state)}
    try:  # 2. 送る
        send(env["MAIL_TO"], subject, body, env=env)
        final, status, result, error = "sent", 200, "alerted", None
    except gmail_sender.SendUnknown as e:  # GmailError の子なので先に受ける。届いたか分からないので、やり直さない
        final, status, result, error = "unknown", 502, "alert_failed", "send_unknown"
        extra.update(reason=type(e).__name__, **_gmail_detail(e))
    except gmail_sender.GmailError as e:
        final, status, result, error = "failed", 502, "alert_failed", "send_failed"
        extra.update(reason=type(e).__name__, **_gmail_detail(e))
    except Exception as e:  # noqa: BLE001  例外の本文には値が混じりうるので型の名前だけ。送れたか分からない
        final, status, result, error = "unknown", 500, "internal_error", "internal_error"
        extra.update(reason=type(e).__name__)

    problem = _write_result(store, path, claimed_plan, claimed_sha, final, now)  # 3. 結果
    extra["watchdog"] = final
    if problem:
        extra["state_write"] = problem
    return done(status, result, error, **extra)


def run(authorization, env, now=None, store=None, send=gmail_sender.send_mail):
    """(HTTP の番号, 応答の dict) を返し、結果を1行のログに出す。now はタイムゾーンつきの受けた時刻。"""
    now = now or datetime.now(timezone.utc)
    day = now.astimezone(JST).strftime("%Y-%m-%d")

    def done(status, result, error=None, **extra):
        cron_log.log_line(PREFIX, status, result, now=now, extra=extra or None)
        obj = {"ok": error is None, "result": result}
        if error is not None:
            obj["error"] = error
        return status, obj

    if not authorized(authorization, env.get("CRON_SECRET")):
        return done(401, "unauthorized", "unauthorized")
    if env.get("MAIL_SEND_ENABLED") != "1":  # 切り替えの前は何もしない
        return done(200, "dry-run")
    if any(not env.get(name) for name in REQUIRED_ENV):  # どの鍵かは出さない
        return done(500, "server_not_configured", "server_not_configured")
    try:
        store = store or gst.default_store_from_env(env)
        return _watch(env, store, send, now, day, done)
    except gst.StoreError as e:  # 読み・取るの失敗（GitHub の番号と型を出す。本文は出さない）
        return done(502, "internal_error", "store_error", reason=type(e).__name__, github_status=e.status)
    except Exception as e:  # noqa: BLE001
        return done(500, "internal_error", "internal_error", reason=type(e).__name__)


# ---------------------------------------------------------------- Vercel の入口

class handler(BaseHTTPRequestHandler):
    env = os.environ  # 試験で差し替える
    store = None  # 試験で差し替える（None なら環境変数の GITHUB_PAT から作る）
    send = staticmethod(gmail_sender.send_mail)  # 試験で差し替える
    clock = staticmethod(lambda: datetime.now(timezone.utc))  # 試験で差し替える

    def _send_json(self, status, obj, extra=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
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
        try:
            status, obj = run(self.headers.get("Authorization"), self.env, self.clock(),
                              store=self.store, send=self.send)
        except Exception as e:  # noqa: BLE001  run は落ちない作りだが、念のため（ログは1行）
            cron_log.log_line(PREFIX, 500, "internal_error", extra={"reason": type(e).__name__})
            status, obj = 500, {"ok": False, "result": "internal_error", "error": "internal_error"}
        self._send_json(status, obj)

    def _not_allowed(self):
        cron_log.log_line(PREFIX, 405, "method_not_allowed")
        self._send_json(405, {"ok": False, "error": "method_not_allowed"}, {"Allow": "GET"})

    # HEAD で送らないように、GET 以外は全部断る
    do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _not_allowed

    def log_message(self, fmt, *args):  # 標準の記録はアクセスの内容を出すので止める
        pass
