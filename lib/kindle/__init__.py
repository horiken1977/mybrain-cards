"""Kindle 同期の部品（`/api/kindle_sync` が読み込む）。標準ライブラリだけ。

元は kindle-highlights の `.sync/sync.py`・`.sync/kindle_tags.py` と、cards の `scripts/kindle_update.py` の
読み込み部分。設計：`.claude/flows/20261204_vercel-only-design/設計書_cards.md` §5-2 の「受け口の中身の置き場所」。

ここにある関数は、ファイルも通信も自分では行わない。元は `open(path)`・`os.listdir`・`os.environ`・`smtplib` で
読み書きしていたところを、すべて引数（中身の文字列・名前の一覧・鍵・取り出し口）に替えた。
Contents API・Notion の呼び出しと Gmail での送信は、受け口の側が行う。

  highlights.py … md の読み解き・書き出し（parse_text・render_highlight・hl_key・load_raw）と、
                  Notion の本のページ → md の差分（group_pages・collect_highlights・plan_book）
  tags.py       … 新しい本のタグの案（語彙の一覧は文字列で受け取る。Claude API は opener で差し替えられる）
  mail.py       … 件名と本文（build_mail・cards_section）。送るのは受け口の側（lib/gmail_sender.py）

kindle の `.sync` と cards の `scripts/kindle_update.py` は、GitHub の旧の道の戻し用にそのまま残してある。
`lib/` を `sys.path` に足して `from kindle import highlights, mail, tags` のように使う（`api/cron_morning.py` の書き方）。
"""
