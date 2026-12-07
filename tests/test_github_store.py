"""Tests for lib/github_store.py. Run: cd 90.mybrain/cards && python3 -m unittest tests/test_github_store.py -v

No network: the transport is replaced by a fake that answers from memory. The token is an invented string."""
import base64
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import github_store as gs  # noqa: E402

TOKEN = "fake-github-pat-0123456789"


class FakeTransport:
    """(method, url, headers, body) を記録し、用意した (status, bytes) を返す。"""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        status, data = self.answers.pop(0)
        return status, data


def j(obj):
    return json.dumps(obj).encode("utf-8")


class ReadTest(unittest.TestCase):
    def test_read_returns_bytes_and_sha(self):
        raw = "今日の計画".encode("utf-8")
        t = FakeTransport((200, j({"content": base64.b64encode(raw).decode(), "sha": "abc123"})))
        store = gs.GitHubStore(TOKEN, transport=t)
        data, sha = store.read("plans/2026-12-07.json")
        self.assertEqual(data, raw)
        self.assertEqual(sha, "abc123")
        method, url, headers, body = t.calls[0]
        self.assertEqual(method, "GET")
        self.assertEqual(url, "https://api.github.com/repos/horiken1977/mybrain-cards/contents/plans/2026-12-07.json?ref=main")
        self.assertIsNone(body)
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)

    def test_read_missing_returns_none(self):
        store = gs.GitHubStore(TOKEN, transport=FakeTransport((404, b"{}")))
        self.assertEqual(store.read("plans/none.json"), (None, None))

    def test_read_error_raises_with_status_and_no_token(self):
        store = gs.GitHubStore(TOKEN, transport=FakeTransport((500, b"oops")))
        with self.assertRaises(gs.StoreError) as cm:
            store.read("plans/x.json")
        self.assertEqual(cm.exception.status, 500)
        self.assertNotIn(TOKEN, str(cm.exception))

    def test_read_json_parses_and_keeps_sha(self):
        plan = {"date": "2026-12-07", "notice": {"state": "claimed"}}
        t = FakeTransport((200, j({"content": base64.b64encode(json.dumps(plan).encode()).decode(), "sha": "s1"})))
        got, sha = gs.GitHubStore(TOKEN, transport=t).read_json("plans/2026-12-07.json")
        self.assertEqual(got, plan)
        self.assertEqual(sha, "s1")


class WriteTest(unittest.TestCase):
    def test_write_with_sha_sends_sha_branch_and_base64(self):
        t = FakeTransport((200, j({"content": {"sha": "new1"}})))
        store = gs.GitHubStore(TOKEN, transport=t)
        new_sha = store.write("plans/d.json", b"{}", "old0", "msg")
        self.assertEqual(new_sha, "new1")
        method, url, headers, body = t.calls[0]
        self.assertEqual(method, "PUT")
        payload = json.loads(body)
        self.assertEqual(payload["sha"], "old0")
        self.assertEqual(payload["branch"], "main")
        self.assertEqual(payload["message"], "msg")
        self.assertEqual(base64.b64decode(payload["content"]), b"{}")
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_create_without_sha_omits_sha_and_accepts_201(self):
        t = FakeTransport((201, j({"content": {"sha": "fresh"}})))
        store = gs.GitHubStore(TOKEN, transport=t)
        self.assertEqual(store.write("plans/new.json", b"x", None, "m"), "fresh")
        payload = json.loads(t.calls[0][3])
        self.assertNotIn("sha", payload)

    def test_409_is_stale_conflict(self):
        store = gs.GitHubStore(TOKEN, transport=FakeTransport((409, b"conflict")))
        with self.assertRaises(gs.ConflictError) as cm:
            store.write("plans/d.json", b"{}", "old0", "m")
        self.assertEqual(cm.exception.reason, "stale")
        self.assertEqual(cm.exception.status, 409)

    def test_422_with_sha_is_stale_conflict(self):
        store = gs.GitHubStore(TOKEN, transport=FakeTransport((422, b"sha wrong")))
        with self.assertRaises(gs.ConflictError) as cm:
            store.write("plans/d.json", b"{}", "old0", "m")
        self.assertEqual(cm.exception.reason, "stale")

    def test_422_without_sha_is_exists_conflict(self):
        store = gs.GitHubStore(TOKEN, transport=FakeTransport((422, b"exists")))
        with self.assertRaises(gs.ConflictError) as cm:
            store.write("plans/d.json", b"{}", None, "m")
        self.assertEqual(cm.exception.reason, "exists")

    def test_other_errors_are_plain_store_errors(self):
        for status in (401, 403, 404, 500):
            store = gs.GitHubStore(TOKEN, transport=FakeTransport((status, b"no")))
            with self.assertRaises(gs.StoreError) as cm:
                store.write("plans/d.json", b"{}", "s", "m")
            self.assertNotIsInstance(cm.exception, gs.ConflictError)
            self.assertEqual(cm.exception.status, status)
            self.assertNotIn(TOKEN, str(cm.exception))

    def test_write_json_writes_indented_utf8_with_newline(self):
        t = FakeTransport((200, j({"content": {"sha": "n"}})))
        gs.GitHubStore(TOKEN, transport=t).write_json("plans/d.json", {"題": "問い"}, "s", "m")
        content = base64.b64decode(json.loads(t.calls[0][3])["content"]).decode("utf-8")
        self.assertEqual(content, json.dumps({"題": "問い"}, ensure_ascii=False, indent=2) + "\n")


class TreeTest(unittest.TestCase):
    def test_root_files_keeps_root_blobs_only_sorted(self):
        tree = {"tree": [
            {"path": "b.md", "type": "blob", "sha": "2"},
            {"path": "plans", "type": "tree", "sha": "t"},
            {"path": "a.md", "type": "blob", "sha": "1"},
            {"path": "plans/x.json", "type": "blob", "sha": "3"},
        ]}
        t = FakeTransport((200, j(tree)))
        got = gs.GitHubStore(TOKEN, transport=t).root_files()
        self.assertEqual(got, [("a.md", "1"), ("b.md", "2")])
        self.assertEqual(t.calls[0][1], "https://api.github.com/repos/horiken1977/mybrain-cards/git/trees/main")

    def test_root_files_error_raises_with_status(self):
        store = gs.GitHubStore(TOKEN, transport=FakeTransport((404, b"")))
        with self.assertRaises(gs.StoreError) as cm:
            store.root_files()
        self.assertEqual(cm.exception.status, 404)


class EnvTest(unittest.TestCase):
    def test_missing_token_refuses_without_printing_anything(self):
        with self.assertRaises(gs.StoreError):
            gs.default_store_from_env({})

    def test_token_read_from_env_name(self):
        store = gs.default_store_from_env({"GITHUB_PAT": TOKEN})
        self.assertEqual(store.repo, "horiken1977/mybrain-cards")


if __name__ == "__main__":
    unittest.main()
