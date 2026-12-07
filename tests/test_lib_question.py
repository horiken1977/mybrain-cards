"""問いの部品（scripts/lib.py の build_question_entry・load_all_cards(files=)・recent_books(books_json=)）の試験。
select_and_post.py から移した部品が同じ形で問いを作ること、中身を引数で受け取っても
フォルダを読んだときと同じ結果になることを確かめる。ネットワークに出ない。作った問いは全部架空。"""
import json
import unittest
from datetime import date
from unittest import mock

import card_fixtures as F
import lib


def card(path, book, qtype_streak="0", claim="架空の主張"):
    text = F.make_card(claim=claim, why="架空の理由", scene="- 架空の場面", history="",
                       status="要復習", next_review="2026-10-04", book=book)
    text = text.replace("streak: 0", f"streak: {qtype_streak}")
    return F.parse(text, path)


class BuildQuestionEntryTest(unittest.TestCase):
    def setUp(self):
        self.a = card("a.md", "本A", claim="架空の主張A")
        self.b = card("b.md", "本B", claim="架空の主張B")

    def test_fill_entry_has_claim_draft_and_fields(self):
        e = lib.build_question_entry(self.a, "fill", [self.a, self.b])
        self.assertEqual(e["card"], "a.md")
        self.assertEqual(e["qtype"], "fill")
        self.assertEqual(e["claim_draft"], "架空の主張A")
        self.assertEqual(e["fields"], ["claim", "why", "scene"])
        self.assertNotIn("text", e)

    def test_recall_entry_has_text_with_axes(self):
        e = lib.build_question_entry(self.a, "recall", [self.a, self.b])
        self.assertEqual(e["fields"], ["text"])
        self.assertIn("本を見ずに", e["text"])
        self.assertTrue(e["text"].endswith("回答の軸：①正確さ ②具体例 ③適用条件 ④次の行動"))

    def test_contrast_uses_another_book_or_falls_back(self):
        with_other = lib.build_question_entry(self.a, "contrast", [self.a, self.b])
        self.assertIn("比較対象：「", with_other["text"])
        alone = lib.build_question_entry(self.a, "contrast", [self.a])
        self.assertIn("比較対象がまだないため", alone["text"])

    def test_html_is_escaped(self):
        c = card("c.md", "本<C>", claim="主張&<b>")
        e = lib.build_question_entry(c, "fill", [c])
        self.assertEqual(e["book"], "本&lt;C&gt;")
        self.assertEqual(e["claim_draft"], "主張&amp;&lt;b&gt;")


class LoadFromContentsTest(unittest.TestCase):
    def test_files_give_the_same_cards_as_the_folder(self):
        import tempfile, os
        texts = {
            "a.md": F.make_card(claim="A", why="B", scene="- C", history="", status="要復習", next_review="2026-10-04", book="本A"),
            "b.md": F.make_card(claim="D", why="E", scene="- F", history="", status="要復習", next_review="2026-10-04", book="本B"),
            "note.txt": "not a card",
            ".hidden.md": F.make_card(claim="G", why="H", scene="- I", history="", status="要復習", next_review="2026-10-04", book="本C"),
        }
        with tempfile.TemporaryDirectory() as d:
            for name, text in texts.items():
                with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                    f.write(text)
            from_folder = [os.path.basename(c["path"]) for c in lib.load_all_cards(d)]
            from_files = [c["path"] for c in lib.load_all_cards(files=texts)]
        self.assertEqual(from_folder, ["a.md", "b.md"])
        self.assertEqual(from_files, from_folder)

    def test_files_are_parsed_as_cards(self):
        text = F.make_card(claim="A", why="B", scene="- C", history="", status="要復習", next_review="2026-10-04", book="本A")
        cards = lib.load_all_cards(files={"x.md": text})
        self.assertEqual(len(cards), 1)
        self.assertEqual(lib.book_name(cards[0]), "本A")
        self.assertEqual(cards[0]["path"], "x.md")


class RecentBooksFromContentsTest(unittest.TestCase):
    BOOKS = json.dumps({"updated": "2026-12-07", "windows": {"365": ["本A"], "183": []}}, ensure_ascii=False)

    def test_books_json_is_used_when_given(self):
        with mock.patch.dict("os.environ", {"RECALL_RECENT_WINDOW": "365"}):
            got = lib.recent_books(today=date(2026, 12, 7), books_json=self.BOOKS)
        self.assertEqual(got, {"本A"})

    def test_bad_books_json_falls_back_to_none(self):
        with mock.patch.dict("os.environ", {"RECALL_RECENT_WINDOW": "365"}):
            self.assertIsNone(lib.recent_books(today=date(2026, 12, 7), books_json="{not json"))

    def test_select_cards_passes_the_contents_through(self):
        cards = [card("a.md", "本A"), card("b.md", "本B")]
        with mock.patch.dict("os.environ", {"RECALL_RECENT_WINDOW": "365"}), \
                mock.patch.object(lib, "today_jst", lambda: date(2026, 12, 7)):
            picked = lib.select_cards(cards, limit=2, recent_json=self.BOOKS)
        self.assertEqual(len(picked), 2)


if __name__ == "__main__":
    unittest.main()
