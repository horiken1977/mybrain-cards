"""Vercel serverless function: GET /api/today — 今日の問いを返す（想起テストの画面が読む）。

設計：`.claude/flows/20261204_vercel-only-design/設計書.md` §5-1。問いは `mybrain-cards` の main の
`plans/<今日(JST)>.json`（朝の受け口 /api/cron_morning が書く）から返す。画面は同じ origin の固定のページ
（`public/index.html`）なので CORS の見出しは要らない（§5-2）。

- 認証はない。今の `today.json` と同じく、誰でも読める（§5-3「公開の度合い」）。返すのは画面が使う項目だけ
  （card・qtype・title・book・text・claim_draft・fields）。`notice`・`watchdog` の印は返さない。
- 今日の計画がない（まだ朝の受け口が動いていない・問いが0件の日）ときはエラーにせず、`questions: []` で 200。
- 読みに失敗したときは 502。GitHub が返した HTTP の番号と誤りの種類（例外の型の名前）をログ1行に出す
  （教訓：外の API を呼ぶ所は最初から番号と種類を出す。`.claude/flows/20261102_exam-card-web.md:180`）。
- ログは `lib/cron_log.py` の形（頭 `cards-today`）。問い・カード名・鍵の値は入れない。
- GITHUB_PAT は読み出しの回数の上限を上げるためだけに、あれば使う（なくても公開 repo は読める）。値は出さない。
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler

# lib/（cron_log.py など）を読めるようにする。api/cron_morning.py と同じ書き方。
_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, "..", "lib"), os.path.join(_HERE, "lib")):  # 開発中の置き場と、配備のあとの置き場の両方
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

import cron_log  # noqa: E402

REPO = "horiken1977/mybrain-cards"
REF = "main"
LOG_PREFIX = "cards-today"
TIMEOUT_SEC = 10
JST = timezone(timedelta(hours=9))

# 画面が使う項目だけを通す（型が違うものは捨てる）
STR_FIELDS = ("card", "qtype", "title", "book", "text", "claim_draft")
MAX_QUESTIONS = 20  # 出題数は今 3 前後。壊れた計画で巨大な応答を返さないための上限


def today_jst(now=None):
    return (now or datetime.now(timezone.utc)).astimezone(JST).date()


def github_read(path, token, timeout=TIMEOUT_SEC):
    """(HTTP の番号, 本文の bytes)。HTTP のエラーも番号で返す。通信の失敗だけ例外になる。"""
    url = "https://api.github.com/repos/%s/contents/%s?ref=%s" % (
        REPO, urllib.parse.quote(path), urllib.parse.quote(REF))
    headers = {
        "Accept": "application/vnd.github.raw",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "mybrain-cards-today",
    }
    if token:
        headers["Authorization"] = "Bearer %s" % token
    req = urllib.request.Request(url, method="GET", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


def clean_question(q):
    """計画の問い1件から、画面が使う項目だけを取り出す。辞書でなければ None。"""
    if not isinstance(q, dict):
        return None
    out = {k: q[k] for k in STR_FIELDS if isinstance(q.get(k), str)}
    fields = q.get("fields")
    if isinstance(fields, list):
        out["fields"] = [f for f in fields if isinstance(f, str)]
    return out if out.get("card") else None


def handle_today(now=None, reader=None, env=None):
    """GET /api/today の中身。(HTTP の番号, 応答の dict, ログの result, ログの extra) を返す。"""
    env = os.environ if env is None else env
    reader = reader or github_read  # 呼ぶ時に引く（試験が module の github_read を差し替えられるように）
    date = today_jst(now).isoformat()
    path = "plans/%s.json" % date
    try:
        status, body = reader(path, env.get("GITHUB_PAT") or "")
    except Exception as e:  # noqa: BLE001  通信の失敗・時間切れ。upstream=0 は「番号なし」
        return 502, {"ok": False, "error": "upstream_error"}, "upstream_error", \
            {"upstream": 0, "error": type(e).__name__}
    if status == 404:
        return 200, {"date": date, "questions": []}, "no_plan", {"questions": 0}
    if status != 200:
        return 502, {"ok": False, "error": "upstream_error"}, "upstream_error", {"upstream": status}
    try:
        plan = json.loads(body.decode("utf-8"))
    except Exception as e:  # noqa: BLE001  壊れた計画は、鍵や中身を出さず型の名前だけ
        return 502, {"ok": False, "error": "invalid_plan"}, "invalid_plan", {"error": type(e).__name__}
    if not isinstance(plan, dict):
        return 502, {"ok": False, "error": "invalid_plan"}, "invalid_plan", {"error": "NotObject"}
    raw = plan.get("questions")
    if raw is None:  # 見張りだけが作った計画（questions がない）。問いはまだない
        return 200, {"date": date, "questions": []}, "no_plan", {"questions": 0}
    if not isinstance(raw, list):
        return 502, {"ok": False, "error": "invalid_plan"}, "invalid_plan", {"error": "QuestionsNotList"}
    questions = [c for c in (clean_question(q) for q in raw[:MAX_QUESTIONS]) if c]
    obj = {"date": date, "questions": questions}
    if plan.get("test") is True:  # テストモード（画面が何度でも回答できる形にする）
        obj["test"] = True
    return 200, obj, "ok", {"questions": len(questions)}


class handler(BaseHTTPRequestHandler):
    def _send(self, status, obj, allow=None):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")  # 朝の受け口が書いたら、すぐ画面に出す
        if allow:
            self.send_header("Allow", allow)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_GET(self):
        try:
            status, obj, result, extra = handle_today()
        except Exception as e:  # noqa: BLE001  想定外でも1行出して 500
            status, obj, result, extra = 500, {"ok": False, "error": "internal_error"}, \
                "internal_error", {"error": type(e).__name__}
        cron_log.log_line(LOG_PREFIX, status, result, extra=extra)
        self._send(status, obj)

    def _method_not_allowed(self):
        cron_log.log_line(LOG_PREFIX, 405, "method_not_allowed")
        self._send(405, {"ok": False, "error": "method_not_allowed"}, allow="GET")

    do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_HEAD = _method_not_allowed

    def log_message(self, format, *args):  # noqa: A002  標準のアクセスログは使わない（cron_log の1行だけ）
        pass
