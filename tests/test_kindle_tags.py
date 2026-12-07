"""lib/kindle/tags.py の試験。ネットワークには出ない（opener を差し替える）。環境変数もファイルも読まない。

実行：cd 90.mybrain/cards && python3 -m unittest tests/test_kindle_tags.py -v
"""
import contextlib
import io
import json
import os
import sys
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
from kindle import tags  # noqa: E402

VOCAB_TEXT = "# コメント\nAI/エージェント\tエージェントの話\nIT/クラウド\tクラウド\n分類なし\t無視される\nAI/エージェント\t重複\n\n"
SECRET = "dummy-key-for-test"


class FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def answering(text, seen=None):
    def opener(req, timeout=None):
        if seen is not None:
            seen.append(req)
        return FakeResponse({"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"})
    return opener


def raising(exc):
    def opener(req, timeout=None):
        raise exc
    return opener


def run(fn, *a, **k):
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        out = fn(*a, **k)
    return out, err.getvalue()


class VocabTest(unittest.TestCase):
    def test_parse_vocab(self):
        v = tags.parse_vocab(VOCAB_TEXT)
        self.assertEqual(list(v), ["AI/エージェント", "IT/クラウド"])
        self.assertEqual(v["AI/エージェント"], "エージェントの話")

    def test_empty_and_none(self):
        self.assertEqual(tags.parse_vocab(""), {})
        self.assertEqual(tags.parse_vocab(None), {})


class ValidateTest(unittest.TestCase):
    def test_keeps_only_vocab_tags_without_duplicates_max_five(self):
        vocab = {f"A/{i}": "" for i in range(8)}
        ans = json.dumps(["A/0", "A/0", "A/1", "ない/タグ", "A/2", "A/3", "A/4", "A/5", 3])
        self.assertEqual(tags.validate("答え：" + ans, vocab), ["A/0", "A/1", "A/2", "A/3", "A/4"])

    def test_broken_answers_give_empty(self):
        v = {"A/b": ""}
        for bad in (None, "", "no array", "[not json]", '{"a": 1}'):
            self.assertEqual(tags.validate(bad, v), [])


class SuggestTest(unittest.TestCase):
    def setUp(self):
        self.vocab = tags.parse_vocab(VOCAB_TEXT)

    def test_no_key_or_no_vocab_does_not_call(self):
        def boom(*a, **k):
            raise AssertionError("must not call the API")
        self.assertEqual(tags.suggest_tags("t", "a", ["x"], self.vocab, "", opener=boom), [])
        self.assertEqual(tags.suggest_tags("t", "a", ["x"], {}, SECRET, opener=boom), [])

    def test_request_shape_and_result(self):
        seen = []
        out, err = run(tags.suggest_tags, "題", "著者", ["文1", "文2"], self.vocab, SECRET,
                       opener=answering('["IT/クラウド", "x/y"]', seen))
        self.assertEqual(out, ["IT/クラウド"])
        req = seen[0]
        self.assertEqual(req.full_url, tags.API_URL)
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("X-api-key"), SECRET)
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body["model"], tags.MODEL)
        self.assertIn("書名: 題", body["messages"][0]["content"])
        self.assertIn("IT/クラウド: クラウド", body["messages"][0]["content"])

    def test_http_error_logs_status_number_and_returns_empty_without_key(self):
        e = urllib.error.HTTPError(tags.API_URL, 529, "overloaded", {}, io.BytesIO(b'{"type":"error"}'))
        out, err = run(tags.suggest_tags, "t", "a", ["x"], self.vocab, SECRET, opener=raising(e))
        self.assertEqual(out, [])
        self.assertIn("HTTP 529", err)
        self.assertNotIn(SECRET, err)

    def test_other_errors_log_the_exception_type(self):
        out, err = run(tags.suggest_tags, "t", "a", ["x"], self.vocab, SECRET, opener=raising(TimeoutError("slow")))
        self.assertEqual(out, [])
        self.assertIn("TimeoutError", err)

    def test_empty_and_off_vocabulary_answers_are_logged(self):
        out, err = run(tags.suggest_tags, "t", "a", ["x"], self.vocab, SECRET, opener=answering("  "))
        self.assertEqual(out, [])
        self.assertIn("答えの本文が空", err)
        out, err = run(tags.suggest_tags, "t", "a", ["x"], self.vocab, SECRET, opener=answering('["外/れ"]'))
        self.assertEqual(out, [])
        self.assertIn("語彙に当たらなかった", err)


class BookTagsTest(unittest.TestCase):
    HLS = [{"text": "文1", "memo": ""}, {"text": "", "memo": "メモだけ"}, {"text": "文2", "memo": ""}]

    def test_key_is_an_argument_not_the_environment(self):
        def boom(*a, **k):
            raise AssertionError("must not call the API")
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": SECRET}):
            self.assertEqual(tags.book_tags("t", "a", self.HLS, VOCAB_TEXT, "", opener=boom), [])

    def test_uses_texts_of_highlights_that_have_text(self):
        seen = []
        out = tags.book_tags("題", "著者", self.HLS, VOCAB_TEXT, SECRET,
                             opener=answering('["AI/エージェント"]', seen))
        self.assertEqual(out, ["AI/エージェント"])
        content = json.loads(seen[0].data.decode("utf-8"))["messages"][0]["content"]
        self.assertIn("- 文1\n- 文2", content)
        self.assertNotIn("メモだけ", content)

    def test_empty_vocabulary_returns_empty(self):
        self.assertEqual(tags.book_tags("t", "a", self.HLS, "", SECRET, opener=answering('["A/b"]')), [])


if __name__ == "__main__":
    unittest.main()
