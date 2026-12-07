"""public/index.html：固定のページの試験（文字の検査と、スクリプトの文法）。ブラウザは使わない。

実行：cd 90.mybrain/cards && python3 -m unittest tests/test_page.py -v
"""
import os
import re
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, "..", "public", "index.html")


def read_page():
    with open(PAGE, encoding="utf-8") as f:
        return f.read()


class PageTest(unittest.TestCase):
    def test_reads_questions_and_grades_on_same_origin(self):
        page = read_page()
        self.assertIn('const TODAY_ENDPOINT = "/api/today";', page)
        self.assertIn('const GRADE_ENDPOINT = "/api/grade";', page)
        self.assertNotIn("github.io", page)       # 旧の Pages の origin
        self.assertNotIn("today.json", page)      # 旧の問いの置き場

    def test_page_is_fixed_not_dated(self):
        page = read_page()
        self.assertIsNone(re.search(r"\b20\d\d-\d\d-\d\d\b", page))  # 日付は /api/today の date から入れる
        self.assertIn("DATE = data.date;", page)

    def test_questions_are_escaped_before_innerhtml(self):
        page = read_page()
        for raw in ("q.text +", "q.title +", "q.book +", "' + q.claim_draft"):
            self.assertNotIn(raw, page)

    def test_handles_no_plan_and_load_error(self):
        page = read_page()
        self.assertIn('id="empty"', page)
        self.assertIn('id="load-error"', page)

    @unittest.skipUnless(shutil.which("node"), "node がないときは文法の検査を省く")
    def test_script_parses(self):
        script = re.search(r"<script>(.*)</script>", read_page(), re.S).group(1)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "page.js")
            with open(path, "w", encoding="utf-8") as f:
                f.write(script)
            r = subprocess.run(["node", "--check", path], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
