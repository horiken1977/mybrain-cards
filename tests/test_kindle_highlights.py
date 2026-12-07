"""lib/kindle/highlights.py の試験。ファイルにも通信にも触れない（open・listdir を呼んだら落ちる）。

文は架空の短いものだけ（公開リポジトリのため。実際の本の文を入れない）。
実行：cd 90.mybrain/cards && python3 -m unittest tests/test_kindle_highlights.py -v
"""
import datetime as dt
import os
import sys
import unicodedata
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
from kindle import highlights as hl  # noqa: E402


def no_io(*a, **k):
    raise AssertionError("file access is not allowed in lib/kindle")


def hlt(text, loc, memo="", url=None):
    return {"text": text, "tags": "", "memo": memo, "loc": str(loc),
            "url": url if url is not None else f"https://example.test/?location={loc}"}


def md(highlights, title="本A", extra_fm=""):
    fm = f"---\ntitle: {title}\nsource:\nauthor: 著者\npublished:\ncreated: 2026-10-01\ndescription:\ntags:\n{extra_fm}---\n"
    return fm + "\n" + "".join(hl.render_highlight(h) for h in highlights)


def quote(text, loc, memo="", href=True):
    lines = ([text] if text else []) + ["Tags: ", f"Memo: {memo}", f"Location: {loc}"]
    rt = {"plain_text": "\n".join(lines)}
    if href:
        rt["href"] = f"https://example.test/?location={loc}"
    return {"type": "quote", "quote": {"rich_text": [rt]}}


def page(pid, title, last=None, author="著者"):
    props = {"Title": {"type": "title", "title": [{"plain_text": title}]},
             "Author": {"type": "rich_text", "rich_text": [{"plain_text": author}]},
             "LinkToBookNotionZ": {"type": "url", "url": "https://example.test/book"}}
    if last:
        props["LastHighlighted"] = {"type": "date", "date": {"start": last}}
    return {"id": pid, "properties": props}


class ParseTextTest(unittest.TestCase):
    def test_roundtrip_with_frontmatter(self):
        hls = [hlt("最初の文。", 10, memo="メモ1"), hlt("次の文。", 25)]
        fm, got = hl.parse_text(md(hls))
        self.assertTrue(fm.startswith("---\ntitle: 本A\n") and fm.endswith("\n---\n"))
        self.assertEqual(got, hls)

    def test_no_frontmatter_and_old_comment_label(self):
        old = "> 古い形。  \n>   \n> _Tags:   \n> Comment: むかしのメモ_ [  \n> <u>_Location: 7_</u>](https://example.test/?location=7)\n"
        fm, got = hl.parse_text(old)
        self.assertEqual(fm, "")
        self.assertEqual(got[0]["memo"], "むかしのメモ")
        self.assertEqual(got[0]["loc"], "7")

    def test_empty_text_gives_nothing(self):
        self.assertEqual(hl.parse_text(""), ("", []))

    def test_does_not_touch_files(self):
        with mock.patch("builtins.open", no_io), mock.patch("os.listdir", no_io):
            hl.parse_text(md([hlt("文。", 1)]))
            hl.plan_book("本A", [page("p1", "本A")], [[quote("文。", 1)]], None)


class NamesTest(unittest.TestCase):
    def test_existing_files_takes_names_not_a_directory(self):
        nfd = unicodedata.normalize("NFD", "がぎ本.md")
        got = hl.existing_files(["本A.md", ".hidden.md", "README.txt", nfd, "dir"])
        self.assertEqual(got, {"本A": "本A.md", unicodedata.normalize("NFC", "がぎ本"): nfd})

    def test_load_raw_takes_texts(self):
        raw = hl.load_raw({"本A.md": md([hlt("文。", 3)]), ".sync.md": md([hlt("x", 1)]), "memo.txt": "x"})
        self.assertEqual(list(raw), ["本A.md"])
        self.assertEqual(raw["本A.md"][0]["loc"], "3")

    def test_safe_name_and_hl_key(self):
        self.assertEqual(hl.safe_name(' a/b:c? '), "a_b_c_")
        self.assertEqual(hl.hl_key(hlt("a b\nc", 5)), ("5", "abc"))


class QuoteTest(unittest.TestCase):
    def test_parse_quote_text_memo_location(self):
        h = hl.parse_quote(quote("一行目\n二行目", 42, memo="私のメモ"))
        self.assertEqual((h["text"], h["memo"], h["loc"]), ("一行目 二行目", "私のメモ", "42"))

    def test_location_from_url_when_missing_and_none_without(self):
        b = {"type": "quote", "quote": {"rich_text": [
            {"plain_text": "文", "href": "https://example.test/?location=88"}]}}
        self.assertEqual(hl.parse_quote(b)["loc"], "88")
        self.assertIsNone(hl.parse_quote({"type": "quote", "quote": {"rich_text": [{"plain_text": "文"}]}}))


class DateTest(unittest.TestCase):
    def test_prop_date_kinds(self):
        self.assertEqual(hl.prop_date(page("p", "t", "2026-12-01"), "LastHighlighted"), dt.date(2026, 12, 1))
        utc = {"properties": {"X": {"type": "last_edited_time", "last_edited_time": "2026-12-01T16:00:00.000Z"}}}
        self.assertEqual(hl.prop_date(utc, "X"), dt.date(2026, 12, 2))  # JST は翌日
        self.assertIsNone(hl.prop_date(page("p", "t"), "LastHighlighted"))

    def test_set_last_highlighted_adds_replaces_and_keeps(self):
        fm = "---\ntitle: t\ntags:\n---\n"
        d = dt.date(2026, 12, 3)
        added = hl.set_last_highlighted(fm, d)
        self.assertTrue(added.endswith("tags:\nlast_highlighted: 2026-12-03\n---\n"))
        self.assertTrue(hl.set_last_highlighted(added, dt.date(2026, 12, 9)).count("last_highlighted:") == 1)
        self.assertEqual(hl.set_last_highlighted(fm, None), fm)
        self.assertEqual(hl.set_last_highlighted("", d), "")


class NewFrontmatterTest(unittest.TestCase):
    def test_seven_items_in_order_with_tags(self):
        fm = hl.new_frontmatter(page("p", "題"), "題", ["IT/クラウド"], today=dt.date(2026, 12, 7))
        self.assertEqual(fm, "---\ntitle: 題\nsource: https://example.test/book\nauthor: 著者\npublished:\n"
                             "created: 2026-12-07\ndescription:\ntags:\n  - \"IT/クラウド\"\n---\n")


class GroupAndCollectTest(unittest.TestCase):
    def test_group_pages_merges_same_title_and_pulls_siblings(self):
        a, b, c = page("1", "本A"), page("2", "本B"), page("3", "本A")
        g = hl.group_pages([a, b])
        self.assertEqual(sorted(g), ["本A", "本B"])
        g2 = hl.group_pages([a], all_pages=[a, b, c])
        self.assertEqual([p["id"] for p in g2["本A"]["pages"]], ["1", "3"])
        self.assertNotIn("本B", g2)
        self.assertEqual(hl.group_pages([page("9", "  ")]), {})

    def test_title_falls_back_to_any_title_property(self):
        p = {"id": "x", "properties": {"名前": {"type": "title", "title": [{"plain_text": "別名の本"}]}}}
        self.assertEqual(hl.page_title(p), "別名の本")

    def test_non_quote_and_locationless_blocks_are_ignored(self):
        blocks = [{"type": "paragraph"}, quote("文1。", 1),
                  {"type": "quote", "quote": {"rich_text": [{"plain_text": "場所なし"}]}}]
        self.assertEqual([h["loc"] for h in hl.collect_highlights([blocks])], ["1"])

    def test_same_location_two_texts_are_two_highlights(self):
        got = hl.collect_highlights([[quote("文A。", 5), quote("文B。", 5)]])
        self.assertEqual([h["text"] for h in got], ["文A。", "文B。"])

    def test_memo_only_block_attaches_to_latest_highlight_at_location(self):
        got = hl.collect_highlights([[quote("文A。", 5), quote("文B。", 5), quote("", 5, memo="あとのメモ")]])
        self.assertEqual([h["memo"] for h in got], ["", "あとのメモ"])

    def test_memo_only_first_then_text(self):
        got = hl.collect_highlights([[quote("", 8, memo="先のメモ"), quote("本文。", 8)]])
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0]["text"], got[0]["memo"]), ("本文。", "先のメモ"))

    def test_same_highlight_on_two_pages_is_merged_and_memos_joined(self):
        got = hl.collect_highlights([[quote("文。", 3, memo="m1", href=False)], [quote("文。", 3, memo="m2")]])
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["memo"], "m1 / m2")
        self.assertTrue(got[0]["url"].endswith("location=3"))


class PlanBookTest(unittest.TestCase):
    def setUp(self):
        self.pages = [page("p1", "本A", last="2026-12-05")]
        self.today = dt.date(2026, 12, 7)

    def plan(self, blocks, existing, **kw):
        return hl.plan_book("本A", self.pages, [blocks], existing, today=self.today, **kw)

    def test_new_book_gets_frontmatter_tags_and_all_highlights(self):
        calls = []

        def suggest(title, author, hls):
            calls.append((title, author, [h["loc"] for h in hls]))
            return ["IT/クラウド"]

        p = self.plan([quote("文1。", 1), quote("文2。", 2)], None, suggest_tags=suggest)
        self.assertEqual(calls, [("本A", "著者", ["1", "2"])])
        self.assertTrue(p["is_new"] and p["write"])
        self.assertIn('  - "IT/クラウド"\n', p["content"])
        self.assertIn("created: 2026-12-07\n", p["content"])
        self.assertIn("last_highlighted: 2026-12-05\n", p["content"])
        self.assertEqual(p["last_highlighted"], "2026-12-05")
        self.assertEqual([h["loc"] for h in p["change"]["new"]], ["1", "2"])
        self.assertEqual(p["change"]["file"], "本A.md")
        self.assertEqual(hl.parse_text(p["content"])[1][0]["text"], "文1。")

    def test_new_book_without_highlights_is_skipped_and_suggest_not_called(self):
        def boom(*a):
            raise AssertionError("tags must not be asked for a book with no highlights")
        self.assertIsNone(self.plan([], None, suggest_tags=boom))

    def test_existing_book_keeps_its_frontmatter_and_does_not_ask_tags(self):
        existing = md([hlt("文1。", 1)], extra_fm='  - "AI/エージェント"\n')

        def boom(*a):
            raise AssertionError("an existing book keeps its tags")
        p = self.plan([quote("文1。", 1), quote("文2。", 2)], existing, suggest_tags=boom, filename="本A.md")
        self.assertFalse(p["is_new"])
        self.assertIn('  - "AI/エージェント"\n', p["content"])
        self.assertEqual([h["loc"] for h in p["new"]], ["2"])
        self.assertEqual(p["memo_updates"], [])

    def test_memo_update_removed_and_no_change(self):
        existing = md([hlt("文1。", 1, memo="古い"), hlt("消える。", 2)])
        p = self.plan([quote("文1。", 1, memo="新しい")], existing)
        self.assertEqual([h["loc"] for h in p["memo_updates"]], ["1"])
        self.assertEqual(p["removed"], [("2", hl.hl_key(hlt("消える。", 2))[1])])
        self.assertTrue(p["write"])
        # 書いた中身をもう一度の入力にすると、同じ結果なので write も change もない
        first = self.plan([quote("文1。", 1)], md([hlt("文1。", 1)]))
        again = self.plan([quote("文1。", 1)], first["content"])
        self.assertFalse(again["write"])
        self.assertIsNone(again["change"])

    def test_empty_notion_result_for_existing_book_does_not_write(self):
        p = self.plan([], md([hlt("文1。", 1)]))
        self.assertFalse(p["write"])  # ハイライトが1つもないときは書かない（元と同じ）
        self.assertEqual(len(p["removed"]), 1)

    def test_suggest_tags_result_is_copied_to_a_list(self):
        p = self.plan([quote("文。", 1)], None, suggest_tags=lambda *a: ("A/b",))
        self.assertIn('  - "A/b"\n', p["content"])


if __name__ == "__main__":
    unittest.main()
