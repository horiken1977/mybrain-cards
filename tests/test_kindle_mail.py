"""lib/kindle/mail.py の試験。送らない（件名と本文を作るだけ）。

実行：cd 90.mybrain/cards && python3 -m unittest tests/test_kindle_mail.py -v
"""
import datetime as dt
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
from kindle import mail  # noqa: E402

NOW = dt.datetime(2026, 12, 7, 14, 0, tzinfo=mail.JST)  # 「昨日」は 2026/12/06


def h(text, loc, memo=""):
    return {"text": text, "tags": "", "memo": memo, "loc": str(loc), "url": f"https://example.test/?location={loc}"}


CHANGES = [
    {"title": "本A", "file": "本A.md", "new": [h("新しい文。", 1, "メモ"), h("", 2)], "memo_updates": [h("あ" * 100, 3, "更新")]},
    {"title": "本B", "file": "本B.md", "new": [h("別の文。", 9)], "memo_updates": []},
]


class BuildMailTest(unittest.TestCase):
    def test_subject_counts_and_body(self):
        subject, body = mail.build_mail(CHANGES, False, now=NOW)
        self.assertEqual(subject, "📚 Kindleハイライト復習 2026/12/06（2冊・3件）")
        self.assertIn("新しいハイライト 3件・メモの追加/更新 1件", body)
        self.assertIn("【1】本A", body)
        self.assertIn("【2】本B", body)
        self.assertIn("・新しい文。\n  💬 メモ\n  📍 Location 1  https://example.test/?location=1", body)
        self.assertIn("・（本文なし・メモのみ）", body)
        self.assertIn("・（メモを追加/更新）" + "あ" * 80 + "…", body)
        self.assertTrue(body.endswith("\n"))

    def test_first_run_lists_books_only(self):
        subject, body = mail.build_mail(CHANGES, True, now=NOW)
        self.assertEqual(subject, "📚 Kindleハイライト同期を開始しました（2冊を更新）")
        self.assertIn("・本A（新規 2件／メモ更新 1件）", body)
        self.assertNotIn("新しい文。", body)

    def test_footer_default_is_the_actions_line_and_can_be_replaced(self):
        _, body = mail.build_mail(CHANGES, False, now=NOW)
        self.assertEqual(body.splitlines()[-1], mail.ACTIONS_FOOTER)
        _, body = mail.build_mail(CHANGES, False, now=NOW, footer="※ Vercel から自動送信。")
        self.assertEqual(body.splitlines()[-1], "※ Vercel から自動送信。")
        self.assertNotIn("GitHub Actions", body)

    def test_cards_section_all_kinds(self):
        report = {"new_cards": [{"title": "題1", "book": "本A"}], "memo_updated": [{"title": "題2", "loc": "4"}],
                  "needs_check": [{"title": "題3", "reason": "消えた"}],
                  "swap_candidates": [{"book": "本B", "loc": "6", "memo": "z" * 90}], "error": "失敗した"}
        lines = mail.cards_section(report)
        self.assertEqual(lines[0], "🃏 Cards の更新")
        text = "\n".join(lines)
        for want in ("Cards の更新に失敗しました：失敗した", "新しいカード：題1（本A）", "メモを反映：題2（Location 4）",
                     "要確認：題3 — 消えた", "入れ替え候補（本B はカード3枚）：Location 6 💬 " + "z" * 60):
            self.assertIn(want, text)
        self.assertNotIn("z" * 61, text)
        self.assertEqual(mail.cards_section(None), [])
        self.assertIn("  変更なし", mail.cards_section({"error": "", "new_cards": []}))

    def test_cards_section_is_appended_before_the_footer(self):
        _, body = mail.build_mail(CHANGES, False, {"new_cards": [{"title": "題1", "book": "本A"}]}, now=NOW)
        self.assertLess(body.index("🃏 Cards の更新"), body.index(mail.ACTIONS_FOOTER))

    def test_no_changes_still_builds(self):
        subject, body = mail.build_mail([], False, now=NOW)
        self.assertEqual(subject, "📚 Kindleハイライト復習 2026/12/06（0冊・0件）")


if __name__ == "__main__":
    unittest.main()
