"""Tests for api/cron_morning.py. Run: cd 90.mybrain/cards && python3 -m unittest tests/test_cron_morning.py -v

No network: urllib.request.urlopen is replaced by FakeHTTP, and the request to the handler
is fed from memory. The secrets are invented strings."""
import contextlib
import io
import json
import os
import sys
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "api"))
import cron_morning  # noqa: E402

SECRET = "fake-cron-secret-0123456789"
PAT = "fake-github-pat"
ENV = {"CRON_SECRET": SECRET, "GITHUB_PAT": PAT}
GOOD = f"Bearer {SECRET}"


class FakeResponse:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeHTTP:
    """Stands in for urlopen. Records every request; answers with `status` or raises `error`."""

    def __init__(self, status=204, error=None):
        self.status = status
        self.error = error
        self.calls = []  # (Request, timeout)

    def __call__(self, req, timeout=None):
        self.calls.append((req, timeout))
        if self.error:
            raise self.error
        return FakeResponse(self.status)


class FakeSocket:
    def __init__(self, raw):
        self.raw = raw
        self.sent = b""

    def makefile(self, *args, **kwargs):
        return io.BytesIO(self.raw)

    def sendall(self, data):
        self.sent += bytes(data)


class QuietHandler(cron_morning.handler):
    def log_message(self, *args):
        pass


class CronMorningTest(unittest.TestCase):
    def setUp(self):
        # 今日の実行の判定は GitHub を読むので、試験では空の応答にする（起動の回数は今まで通り）
        p = mock.patch.object(cron_morning, "fetch_json", return_value=None)
        p.start()
        self.addCleanup(p.stop)

    def get(self, auth=None, env=ENV, fake=None):
        """GET /api/cron_morning を handler に通し、(status, JSON, FakeHTTP, stderr) を返す。"""
        fake = fake or FakeHTTP()
        lines = ["GET /api/cron_morning HTTP/1.1", "Host: example.invalid"]
        if auth is not None:
            lines.append(f"Authorization: {auth}")
        sock = FakeSocket(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        err = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("urllib.request.urlopen", fake), contextlib.redirect_stderr(err):
            QuietHandler(sock, ("127.0.0.1", 0), None)
        head, body = sock.sent.split(b"\r\n\r\n", 1)
        for secret in (SECRET, PAT):
            self.assertNotIn(secret, sock.sent.decode("utf-8"))
            self.assertNotIn(secret, err.getvalue())
        return int(head.split()[1]), json.loads(body), fake, err.getvalue()

    def test_missing_or_wrong_secret_is_401_without_calling_github(self):
        for auth in (None, "", "Bearer ", "Bearer wrong", SECRET, f"token {SECRET}",
                     f"bearer {SECRET}", GOOD + "x", GOOD[:-1], "Bearer \xe9"):
            with self.subTest(auth=auth):
                status, obj, fake, _ = self.get(auth)
                self.assertEqual((status, obj["ok"]), (401, False))
                self.assertEqual(fake.calls, [])

    def test_unset_cron_secret_rejects_everything(self):
        for env in ({"GITHUB_PAT": PAT}, {"GITHUB_PAT": PAT, "CRON_SECRET": ""}):
            for auth in (None, "Bearer ", "Bearer None", GOOD):
                with self.subTest(env=env.get("CRON_SECRET"), auth=auth):
                    status, _, fake, _ = self.get(auth, env=env)
                    self.assertEqual(status, 401)
                    self.assertEqual(fake.calls, [])

    def test_success_dispatches_the_workflow_exactly_once(self):
        for github_status in (204, 200):
            with self.subTest(github_status=github_status):
                status, obj, fake, err = self.get(GOOD, fake=FakeHTTP(github_status))
                self.assertEqual((status, obj), (200, {"ok": True, "workflow": "daily-question.yml"}))
                self.assertEqual(err, "")
                self.assertEqual(len(fake.calls), 1)
                req, timeout = fake.calls[0]
                self.assertEqual(req.get_method(), "POST")
                self.assertEqual(req.full_url, "https://api.github.com/repos/horiken1977/mybrain-cards"
                                               "/actions/workflows/daily-question.yml/dispatches")
                self.assertEqual(req.get_header("Authorization"), f"Bearer {PAT}")
                self.assertEqual(json.loads(req.data), {"ref": "main"})
                self.assertTrue(timeout)

    def test_github_http_error_is_502_and_logged(self):
        for code in (401, 403, 404, 422, 500):
            with self.subTest(code=code):
                error = urllib.error.HTTPError(cron_morning.DISPATCH_URL, code, "error", {}, None)
                status, obj, fake, err = self.get(GOOD, fake=FakeHTTP(error=error))
                self.assertEqual((status, obj), (502, {"ok": False, "error": "github_error", "github_status": code}))
                self.assertEqual(len(fake.calls), 1)  # 再試行しない
                self.assertIn(str(code), err)

    def test_network_failure_is_502(self):
        for error in (urllib.error.URLError("down"), TimeoutError(), ConnectionResetError()):
            with self.subTest(error=type(error).__name__):
                status, obj, fake, err = self.get(GOOD, fake=FakeHTTP(error=error))
                self.assertEqual((status, obj["error"]), (502, "github_unreachable"))
                self.assertEqual(len(fake.calls), 1)
                self.assertIn("github_unreachable", err)

    def test_unexpected_status_is_not_success(self):
        status, obj, _, _ = self.get(GOOD, fake=FakeHTTP(202))
        self.assertEqual((status, obj["github_status"]), (502, 202))

    def test_missing_pat_is_500_without_calling_github(self):
        status, obj, fake, _ = self.get(GOOD, env={"CRON_SECRET": SECRET})
        self.assertEqual((status, obj["error"]), (500, "missing_github_pat"))
        self.assertEqual(fake.calls, [])


if __name__ == "__main__":
    unittest.main()
