"""Vercel serverless function: Vercel Cron calls this (GET /api/cron_morning) and it
starts the daily-question workflow with a GitHub workflow_dispatch. GitHub's own
`schedule:` trigger ran hours late, so the clock moved to Vercel (2026-12-02).

Vercel Cron sends `Authorization: Bearer <CRON_SECRET>` and does not retry a failed
run (https://vercel.com/docs/cron-jobs/manage-cron-jobs). CRON_SECRET and GITHUB_PAT
(needs Actions: write) live only in Vercel environment variables, never in this repo.
Nothing from them is written to the response or the log."""
import hmac
import http.client
import json
import os
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler

# lib/（gmail_sender.py など）を読めるようにする。exam の api/exam.py と同じ書き方。
_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, "..", "lib"), os.path.join(_HERE, "lib")):  # 開発中の置き場と、配備のあとの置き場の両方
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

REPO = "horiken1977/mybrain-cards"
WORKFLOW = "daily-question.yml"
REF = "main"
DISPATCH_URL = f"https://api.github.com/repos/{REPO}/actions/workflows/{WORKFLOW}/dispatches"
TIMEOUT_SEC = 20


def authorized(header, secret):
    """CRON_SECRET が未設定のときは、どんなヘッダーも通さない。"""
    if not secret or not header:
        return False
    return hmac.compare_digest(header.encode("utf-8"), f"Bearer {secret}".encode("utf-8"))


def dispatch_workflow(token):
    """workflow_dispatch を1回だけ呼び、GitHub の HTTP ステータスを返す。inputs は渡さない
    （出題数は workflow 側のリポジトリ変数 RECALL_LIMIT のまま）。"""
    req = urllib.request.Request(DISPATCH_URL, data=json.dumps({"ref": REF}).encode("utf-8"), method="POST")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "mybrain-cards-cron")
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
        return resp.status


def _failed(status, code, github_status=None):
    # 再試行はされないので、失敗は Vercel の実行ログに残す
    print(f"cron_morning failed: {code} github_status={github_status}", file=sys.stderr)
    obj = {"ok": False, "error": code}
    if github_status is not None:
        obj["github_status"] = github_status
    return status, obj


def handle_cron(auth_header):
    """(HTTP ステータス, 返す JSON) を返す。"""
    if not authorized(auth_header, os.environ.get("CRON_SECRET", "")):
        return 401, {"ok": False, "error": "unauthorized"}
    token = os.environ.get("GITHUB_PAT", "")
    if not token:
        return _failed(500, "missing_github_pat")
    try:
        github_status = dispatch_workflow(token)
    except urllib.error.HTTPError as e:
        return _failed(502, "github_error", e.code)
    except (OSError, http.client.HTTPException):  # URLError・タイムアウト・切断
        return _failed(502, "github_unreachable")
    # 成功は 204（実行の情報を返す形なら 200）
    if github_status not in (200, 204):
        return _failed(502, "github_error", github_status)
    return 200, {"ok": True, "workflow": WORKFLOW}


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        status, obj = handle_cron(self.headers.get("Authorization"))
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(json.dumps(obj).encode("utf-8"))
