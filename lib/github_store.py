"""cards の保存の部品（Vercel の受け口から使う）。標準ライブラリだけで書く。

データの置き場は horiken1977/mybrain-cards の main（設計：`.claude/flows/20261204_vercel-only-design/設計書_cards.md:46`・`:56`）。
GitHub は置き場だけにし、起動はしない。この部品が使うのは次の2つ：

- Contents API：ファイルを1つずつ読む・書く。書くときは、読んだときの sha を付ける。
  新しく作るファイル（その日の計画など）は sha を付けずに作る。
- Git Trees API：根の直下のファイル（blob）の一覧と sha を1回で取る。

409・422 の扱い（設計書_cards.md:59・cron_common.md §3）：
- sha を付けて書いて 409（sha が古い）・422（sha の食い違い）なら ConflictError。呼び出し側は読み直す。
- sha を付けずに作って 422（既にある）も ConflictError（reason="exists"）。先に別の回が作った版がある。
- それ以外の失敗（401・403・404・5xx など）は StoreError。status に HTTP の番号を入れる。

鍵は値をコードに書かない。環境変数の名前だけを使う：GITHUB_PAT（Contents の write と read）。
例外のメッセージ・戻り値には鍵・本文・ファイルの中身を入れない。
"""

from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
REPO = "horiken1977/mybrain-cards"
BRANCH = "main"
ENV_TOKEN = "GITHUB_PAT"
TIMEOUT_SECONDS = 20
USER_AGENT = "mybrain-cards-cron"


class StoreError(Exception):
    """保存の失敗。status は HTTP の番号（通信の失敗は None）。メッセージに値は入れない。"""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class ConflictError(StoreError):
    """書き込みが競合した。reason は "stale"（sha が古い・食い違い）か "exists"（新規なのに既にある）。"""

    def __init__(self, message, status, reason):
        super().__init__(message, status)
        self.reason = reason


def _default_transport(method, url, headers, body):
    """(status, bytes)。HTTP のエラーも (status, 本文) で返す。通信の失敗だけ例外になる。"""
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as res:
            return res.status, res.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class GitHubStore:
    def __init__(self, token, repo=REPO, branch=BRANCH, transport=_default_transport):
        if not token:
            raise StoreError("GITHUB_PAT が要る（値は表示しない）")
        self.repo = repo
        self.branch = branch
        self._token = token  # 値は表示しない
        self._transport = transport

    def _headers(self, json_body=False):
        h = {
            "Authorization": "Bearer %s" % self._token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        }
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def _contents_url(self, path):
        return "%s/repos/%s/contents/%s" % (API, self.repo, urllib.parse.quote(path))

    def read(self, path):
        """(内容の bytes, sha)。無ければ (None, None)。読むだけ。"""
        url = self._contents_url(path) + "?ref=" + urllib.parse.quote(self.branch)
        status, body = self._transport("GET", url, self._headers(), None)
        if status == 404:
            return None, None
        if status != 200:
            raise StoreError("読めない（%d）：%s" % (status, path), status=status)
        obj = json.loads(body)
        return base64.b64decode(obj["content"]), obj["sha"]

    def write(self, path, data, sha, message):
        """書く。sha を渡せばその版の上に書く。sha が None なら新しく作る。戻りは書いたあとの sha。

        409 と 422（sha 付き）は ConflictError(reason="stale")。422（sha なし）は reason="exists"。"""
        payload = {
            "message": message,
            "content": base64.b64encode(data).decode("ascii"),
            "branch": self.branch,
        }
        if sha is not None:
            payload["sha"] = sha
        status, body = self._transport("PUT", self._contents_url(path), self._headers(True),
                                       json.dumps(payload).encode("utf-8"))
        if status in (200, 201):
            return json.loads(body)["content"]["sha"]
        if status == 409 or (status == 422 and sha is not None):
            raise ConflictError("保存が競合（sha が古い）：%s" % path, status, "stale")
        if status == 422:
            raise ConflictError("既にある（先に保存された版）：%s" % path, status, "exists")
        raise StoreError("書けない（%d）：%s" % (status, path), status=status)

    def read_json(self, path):
        """(中身の dict, sha)。無ければ (None, None)。"""
        data, sha = self.read(path)
        if data is None:
            return None, None
        return json.loads(data.decode("utf-8")), sha

    def write_json(self, path, obj, sha, message):
        """dict を JSON（インデント2・日本語はそのまま・末尾に改行）で書く。戻りは新しい sha。"""
        text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
        return self.write(path, text.encode("utf-8"), sha, message)

    def root_files(self):
        """根の直下のファイル（blob）の [(パス, sha)]。Git Trees API で1回。フォルダの中は見ない。"""
        url = "%s/repos/%s/git/trees/%s" % (API, self.repo, urllib.parse.quote(self.branch))
        status, body = self._transport("GET", url, self._headers(), None)
        if status != 200:
            raise StoreError("一覧が取れない（%d）" % status, status=status)
        tree = json.loads(body).get("tree") or []
        return sorted((t["path"], t["sha"]) for t in tree
                      if t.get("type") == "blob" and "/" not in t.get("path", ""))


def default_store_from_env(env=None):
    """環境変数 GITHUB_PAT から作る。値は表示しない。"""
    env = os.environ if env is None else env
    return GitHubStore(env.get(ENV_TOKEN))
