"""lib/kindle/cards_update.py の試験。ファイルにも通信にも触れない（Claude は偽の ask・偽の opener）。
元の scripts/kindle_update.py と同じ結果になることを、同じ入力で確かめる。文は架空の短いものだけ（公開リポジトリのため）。
実行：cd 90.mybrain/cards && python3 -m unittest discover -s tests -p 'test_kindle_cards_update.py' -v
"""
import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error

import card_fixtures as F  # noqa: F401  scripts/ を sys.path に足す

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import lib as card_lib  # noqa: E402  scripts/lib.py
import kindle_update as ku  # noqa: E402  元（戻し用に残してある）
from kindle import cards_update as cu  # noqa: E402

TODAY = dt.date(2026, 12, 7)


def hl(text, loc, memo=""):
    return {"text": text, "tags": "", "memo": memo, "loc": str(loc), "url": "https://example.test/?location=%s" % loc}


def card(title, book, src, loc, quote="既存の引用", memo=None, tags="テスト"):
    m = "- 自分のメモ（location %s）：%s\n\n" % (loc, memo) if memo else ""
    return (f"---\ntitle: {title}\ntype: card\nbook: \"[[entities/{book}]]\"\nstatus: 要復習\npriority: 高\n"
            f"last_reviewed:\nnext_review: 2026-10-04\nstreak: 0\ntags: [{tags}]\n---\n\n"
            f"## 主張\n\n架空の主張。\n\n## 根拠\n\n> {quote}\n\n[Kindle location {loc}](https://example.test/?location={loc})\n\n"
            f"{m}原本：`raw/kindle/{src}`\n\n## なぜ自分に重要か\n\n理由\n\n## 使う場面\n\n- 場面\n\n## 回答履歴\n")


def parsed(text, name="c.md"):
    return card_lib.parse_card(name, text)


class ParityTest(unittest.TestCase):
    def test_follow_card_matches_the_original(self):
        cases = [
            (card("A", "本A", "本A.md", 10, memo="古いメモ"), [hl("既存の引用です", 10, "新しいメモ")]),
            (card("A", "本A", "本A.md", 10), [hl("既存の引用です", 10, "初めてのメモ")]),
            (card("A", "本A", "本A.md", 10, memo="同じ"), [hl("既存の引用です", 10, "同じ")]),
            (card("A", "本A", "本A.md", 10), [hl("別の文", 10)]),  # 本文が変わった
            (card("A", "本A", "本A.md", 10), [hl("既存の引用", 99)]),  # Notion にない
            (card("A", "本A", "本A.md", 10, quote="前半…後半"), [hl("前半の途中の後半", 10, "メモ")]),
        ]
        for text, hls in cases:
            with self.subTest(text=text[:60]):
                old = ku.follow_card(ku.card_info(parsed(text), ), hls) if False else None
                info_old = ku.card_info(parsed(text))
                info_new = cu.card_info(parsed(text), card_lib)
                self.assertEqual(ku.follow_card(info_old, hls), cu.follow_card(info_new, hls))
                self.assertEqual({k: v for k, v in info_old.items() if k != "card"},
                                 {k: v for k, v in info_new.items() if k != "card"})

    def test_render_card_matches_the_original(self):
        h = hl("引用", 10, "メモ\n二行目")
        for memo_h in (h, hl("引用", 11)):
            args = ("題", "本", ["a", "b"], " 主張 ", "引用", memo_h, "本.md", "2026-12-07")
            self.assertEqual(ku.render_card(*args), cu.render_card(*args))

    def test_recent_books_matches_the_original(self):
        files = {"a.md": "---\ntitle: x\nlast_highlighted: 2026-12-07\n---\n\n本文\n",
                 "b.md": "---\ntitle: x\nlast_highlighted: 2026-06-07\n---\n",
                 "c.md": "---\ntitle: x\nlast_highlighted: 2025-12-06\n---\n",
                 "d.md": "---\ntitle: x\nlast_highlighted: 2026-12-08\n---\n",  # 未来
                 "e.md": "---\ntitle: x\n---\n\n本文\n", "f.md": "本文だけ",
                 ".hidden.md": "---\nlast_highlighted: 2026-12-07\n---\n"}
        infos = [{"book": b, "src": [s]} for b, s in
                 (("A", "a.md"), ("B", "b.md"), ("C", "c.md"), ("D", "d.md"), ("E", "e.md"), ("F", "f.md"),
                  ("G", "missing.md"), ("A", "a.md"))]
        with tempfile.TemporaryDirectory() as d:
            for n, t in files.items():
                with open(os.path.join(d, n), "w", encoding="utf-8") as f:
                    f.write(t)
            self.assertEqual(ku.recent_books(d, infos, TODAY), cu.recent_books(files, infos, TODAY))
        self.assertEqual(cu.recent_books(files, infos, TODAY), {"365": ["A", "B"], "183": ["A", "B"]})

    def test_read_last_highlighted_edge_cases(self):
        self.assertIsNone(cu.read_last_highlighted(""))
        self.assertIsNone(cu.read_last_highlighted("last_highlighted: 2026-12-07\n"))  # frontmatter の外
        self.assertIsNone(cu.read_last_highlighted("---\nlast_highlighted: 2026-13-45\n---\n"))
        self.assertEqual(cu.read_last_highlighted("---\nlast_highlighted: 2026-12-07\n---\n"), dt.date(2026, 12, 7))


class UpdateCardsTest(unittest.TestCase):
    def setUp(self):
        self.cards = {
            "既存A.md": card("既存A", "本A", "本A.md", 10, memo="古いメモ"),
            "既存B.md": card("既存B", "本B", "本B.md", 5),
        }
        self.raw = {"本A.md": [hl("既存の引用です", 10, "新しいメモ")], "本B.md": [hl("既存の引用", 5)],
                    "新刊.md": [hl("新刊の一文目", 1, "メモ"), hl("新刊の二文目", 2)]}
        self.kindle = {"本A.md": "---\nlast_highlighted: 2026-12-01\n---\n", "本B.md": "---\n---\n",
                       "新刊.md": "---\nlast_highlighted: 2026-12-07\n---\n"}

    def asker(self, answer, calls=None):
        def ask(*args):
            if calls is not None:
                calls.append(args)
            return answer
        return ask

    def run_update(self, changed=None, ask=None, backfill=False, cards=None):
        return cu.update_cards(card_lib, cards or self.cards, self.raw, changed or {}, self.kindle, TODAY,
                               ask=ask, backfill=backfill)

    def test_memo_update_is_written_for_every_card_every_day_even_without_changes(self):
        writes, report, recent = self.run_update()
        self.assertEqual(list(writes), ["既存A.md"])
        self.assertIn("- 自分のメモ（location 10）：新しいメモ", writes["既存A.md"])
        self.assertEqual(report["memo_updated"], [{"title": "既存A", "loc": "10"}])
        self.assertEqual(report["needs_check"], [])
        self.assertEqual(recent["updated"], "2026-12-07")
        self.assertEqual(recent["windows"]["183"], ["本A", "本B"][:1] + [])  # 本A は 12-01（窓の中）、本B は日付なし

    def test_new_book_gets_cards_only_when_changed_or_backfill(self):
        answer = {"book": "新刊の本", "cards": [{"title": "新刊の要点", "loc": "1", "quote": "新刊の一文目", "claim": "主張。",
                                               "tags": ["テスト", " ", "x", "y"]}]}
        calls = []
        writes, report, _ = self.run_update(changed={}, ask=self.asker(answer, calls))
        self.assertEqual((calls, report["new_cards"]), ([], []))  # 変わっていない本は聞かない
        changed = {"新刊.md": {"title": "新刊", "file": "新刊.md", "new": self.raw["新刊.md"], "memo_updates": []}}
        writes, report, _ = self.run_update(changed=changed, ask=self.asker(answer, calls))
        self.assertEqual(len(calls), 1)
        self.assertEqual(report["new_cards"], [{"title": "新刊の要点", "book": "新刊の本"}])
        text = writes["新刊の要点.md"]
        self.assertIn('book: "[[entities/新刊の本]]"', text)
        self.assertIn("tags: [テスト, x]", text)  # 最大2つ・空は捨てる
        self.assertIn("- 自分のメモ（location 1）：メモ", text)
        self.assertIn("next_review: 2026-12-07", text)
        calls.clear()
        self.run_update(changed={}, ask=self.asker(answer, calls), backfill=True)
        self.assertEqual(len(calls), 1)  # backfill はカードのない本すべて

    def test_invalid_cards_are_dropped_mechanically(self):
        good = {"title": "良い/題", "loc": "Location 1", "quote": "「新刊の一文目」", "claim": "x", "tags": ["t"]}
        batches = [
            [{"title": "既存A", "loc": "1", "quote": "新刊の一文目", "claim": "x", "tags": []},          # 題が使われている
             {"title": "言い換え", "loc": "1", "quote": "新刊の一文目と違う文", "claim": "x", "tags": []},  # 一字一句でない
             good],
            [{"title": "場所違い", "loc": "2", "quote": "新刊の一文目", "claim": "x", "tags": []},        # loc が合わない
             {"title": "長すぎる", "loc": "1", "quote": "新刊の一文目" * 40, "claim": "x", "tags": []},
             good],
            [good, dict(good), dict(good, title="四枚目"), dict(good, title="五枚目")],  # 同じ題は2度作らない・最大3枚
        ]
        changed = {"新刊.md": {"title": "新刊", "file": "新刊.md", "new": self.raw["新刊.md"], "memo_updates": []}}
        for i, cards in enumerate(batches):
            with self.subTest(batch=i):
                writes, report, _ = self.run_update(changed=changed, ask=self.asker({"book": "本", "cards": cards}))
                titles = [c["title"] for c in report["new_cards"]]
                self.assertEqual(titles, ["良い・題"] if i < 2 else ["良い・題", "四枚目"])  # / は ・ に、loc は数字だけに
                self.assertIn("良い・題.md", writes)

    def test_book_with_three_cards_gets_swap_candidate_not_new_cards(self):
        cards = dict(self.cards)
        for i in (1, 2, 3):
            cards["満員%d.md" % i] = card("満員%d" % i, "満員の本", "満員.md", i)
        self.raw["満員.md"] = [hl("既存の引用", 1), hl("新しい文", 9, "メモ付き")]
        changed = {"満員.md": {"title": "満員", "file": "満員.md", "new": [hl("新しい文", 9, "メモ付き")],
                               "memo_updates": []}}
        calls = []
        _, report, _ = self.run_update(changed=changed, ask=self.asker({"book": "", "cards": []}, calls),
                                       cards=cards)
        self.assertEqual(calls, [])
        self.assertEqual(report["swap_candidates"], [{"book": "満員の本", "loc": "9", "memo": "メモ付き"}])

    def test_needs_check_only_for_changed_books_but_total_counts_all(self):
        self.raw["本B.md"] = [hl("別の文", 5)]  # 引用が見つからない
        _, report, _ = self.run_update()
        self.assertEqual((report["needs_check"], report["needs_check_total"]), ([], 1))
        changed = {"本B.md": {"title": "本B", "file": "本B.md", "new": [], "memo_updates": []}}
        _, report, _ = self.run_update(changed=changed)
        self.assertEqual(len(report["needs_check"]), 1)

    def test_ask_failure_is_reported_and_other_books_go_on(self):
        calls = []

        def ask(title, *a):
            calls.append(title)
            if title == "新刊":
                raise cu.ClaudeError("Claude が 401 を返した", status=401)
            return {"book": "二冊目", "cards": []}

        self.raw["二冊目.md"] = [hl("二冊目の文", 1)]
        changed = {n: {"title": n[:-3], "file": n, "new": self.raw[n], "memo_updates": []}
                   for n in ("新刊.md", "二冊目.md")}
        _, report, _ = self.run_update(changed=changed, ask=ask)
        self.assertEqual(sorted(calls), ["二冊目", "新刊"])  # 本の順は raw の名前順
        self.assertIn("新刊: Claude が 401 を返した", report["error"])
        self.assertEqual(report["error_status"], 401)

    def test_no_time_left_skips_claude_and_says_so(self):
        calls = []
        changed = {"新刊.md": {"title": "新刊", "file": "新刊.md", "new": self.raw["新刊.md"], "memo_updates": []}}
        _, report, _ = cu.update_cards(card_lib, self.cards, self.raw, changed, self.kindle, TODAY,
                                       ask=self.asker({"book": "", "cards": []}, calls), time_left=lambda: 0)
        self.assertEqual(calls, [])
        self.assertIn("時間が足りず", report["error"])

    def test_no_ask_skips_new_cards_like_no_ai(self):
        changed = {"新刊.md": {"title": "新刊", "file": "新刊.md", "new": self.raw["新刊.md"], "memo_updates": []}}
        writes, report, _ = self.run_update(changed=changed, ask=None)
        self.assertEqual(report["new_cards"], [])
        self.assertNotIn("新刊の要点.md", writes)


class ClaudeAskTest(unittest.TestCase):
    class Resp:
        def __init__(self, obj):
            self.b = json.dumps(obj).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self.b

    def ask_with(self, opener):
        return cu.claude_ask("fake-key", opener=opener)("本", [hl("文", 1, "メモ")], 3, ["既存"], ["別の題"], ["タグ"])

    def test_request_has_the_original_instructions_schema_and_beta(self):
        seen = {}

        def opener(req, timeout=None):
            seen["req"], seen["timeout"] = req, timeout
            return self.Resp({"content": [{"type": "text", "text": '{"book":"本","cards":[]}'}], "stop_reason": "end_turn"})

        self.assertEqual(self.ask_with(opener), {"book": "本", "cards": []})
        req = seen["req"]
        body = json.loads(req.data)
        self.assertEqual(req.full_url, "https://api.anthropic.com/v1/messages")
        self.assertEqual(req.get_header("X-api-key"), "fake-key")
        self.assertEqual(req.get_header("Anthropic-beta"), "server-side-fallback-2026-07-01")
        self.assertEqual((body["model"], body["max_tokens"], body["fallbacks"]), ("claude-sonnet-5-5", 16000, "default"))
        self.assertEqual(body["output_config"], {"effort": "medium", "format": {"type": "json_schema", "schema": cu.SCHEMA}})
        self.assertEqual(body["system"], ku.SYSTEM.format(slots=3, max_quote=ku.MAX_QUOTE_CHARS))
        self.assertEqual(body["messages"][0]["content"],
                         "# 本\n本\n\n# 候補のハイライト\n- Location 1：文\n  本人のメモ：メモ\n\n# この本の既存カード\n- 既存\n\n"
                         "# 他の本の既存カード（論点の重複を避ける）\n別の題\n\n# 既存のタグ一覧\nタグ")
        self.assertEqual(cu.SCHEMA, ku.SCHEMA)
        self.assertEqual(cu.SYSTEM, ku.SYSTEM)

    def test_failures_carry_status_and_never_the_key_or_body(self):
        def http(code):
            def opener(req, timeout=None):
                raise urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(b"fake-key secret body"))
            return opener

        for code in (400, 401, 429, 500):
            with self.assertRaises(cu.ClaudeError) as cm:
                self.ask_with(http(code))
            self.assertEqual(cm.exception.status, code)
            self.assertNotIn("fake-key", str(cm.exception))
            self.assertNotIn("secret body", str(cm.exception))

        def boom(req, timeout=None):
            raise TimeoutError("fake-key")

        with self.assertRaises(cu.ClaudeError) as cm:
            self.ask_with(boom)
        self.assertIsNone(cm.exception.status)
        self.assertNotIn("fake-key", str(cm.exception))
        for resp in ({"stop_reason": "refusal", "content": []}, {"stop_reason": "max_tokens", "content": []},
                     {"stop_reason": "end_turn", "content": []},
                     {"stop_reason": "end_turn", "content": [{"type": "text", "text": "JSON ではない"}]}):
            with self.assertRaises(cu.ClaudeError):
                self.ask_with(lambda req, timeout=None, r=resp: self.Resp(r))


class NoIoTest(unittest.TestCase):
    def test_module_does_not_open_files_read_env_or_import_sdk(self):
        import ast
        with open(os.path.join(HERE, "..", "lib", "kindle", "cards_update.py"), encoding="utf-8") as f:
            tree = ast.parse(f.read())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, ast.Import):
                names.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module)
        for forbidden in ("open", "environ", "listdir", "exists", "smtplib", "anthropic", "getenv"):
            self.assertNotIn(forbidden, names, forbidden)


if __name__ == "__main__":
    unittest.main()
