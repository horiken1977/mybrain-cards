"""Kindle 同期のメールの件名と本文を作る部分。

元：kindle-highlights の `.sync/sync.py` の `cards_section`・`build_mail`。件名・本文の形は元のまま。
送る部分（元 `send_mail`。SMTP と Gmail のアプリパスワード）は移さない。送るのは `lib/gmail_sender.py`
（Gmail API）で、受け口の側が行う（設計書_cards.md §5-2）。

元は `datetime.now` を中で読んでいたので、日付は `now` で渡せる（試験用）。本文の最後の1行は、Actions から送る
元の文のままが既定。Vercel から送るときは `footer` で替える。
"""
import datetime as dt

JST = dt.timezone(dt.timedelta(hours=9))
RULE = "━━━━━━━━━━━━━━━━━━━━"
ACTIONS_FOOTER = ("※ GitHub Actions（kindle-highlights）から自動送信。"
                  "前回の実行以降に Notion に増えたハイライトを送っています。")


def cards_section(report):
    """Cards の更新（cards の `scripts/kindle_update.py`）が何をしたかのメールの行。"""
    if not report:
        return []
    lines = ["🃏 Cards の更新"]
    if report.get("error"):
        lines.append(f"  ⚠️ Cards の更新に失敗しました：{report['error']}（Actions のログを確認）")
    for c in report.get("new_cards", []):
        lines.append(f"  ・新しいカード：{c['title']}（{c['book']}）")
    for c in report.get("memo_updated", []):
        lines.append(f"  ・メモを反映：{c['title']}（Location {c['loc']}）")
    for c in report.get("needs_check", []):
        lines.append(f"  ・要確認：{c['title']} — {c['reason']}")
    for c in report.get("swap_candidates", []):
        lines.append(f"  ・入れ替え候補（{c['book']} はカード3枚）：Location {c['loc']} 💬 {c['memo'][:60]}")
    if len(lines) == 1:
        lines.append("  変更なし")
    lines.append("  新しいカードは補完の問いで、主張を自分の言葉に直し「なぜ重要か」「使う場面」を書く。")
    return lines + ["", RULE, ""]


def build_mail(changes, first_run, cards_report=None, now=None, footer=ACTIONS_FOOTER):
    """-> (件名, 本文)。`changes` は `highlights.plan_book` の `change` の一覧。
    `now` は日時（省略なら今の日本時間）、`footer` は本文の最後の1行。"""
    now = now or dt.datetime.now(JST)
    day = (now - dt.timedelta(days=1)).strftime("%Y/%m/%d")
    n_new = sum(len(c["new"]) for c in changes)
    n_memo = sum(len(c["memo_updates"]) for c in changes)
    lines = [RULE, f"📚 {day} のKindleハイライト復習", ""]
    if first_run:
        subject = f"📚 Kindleハイライト同期を開始しました（{len(changes)}冊を更新）"
        lines = ["Kindleハイライトの自動同期を開始しました。初回のため、本文は送らず更新した書籍の一覧だけ送ります。", ""]
        for c in changes:
            lines.append(f"・{c['title']}（新規 {len(c['new'])}件／メモ更新 {len(c['memo_updates'])}件）")
        return subject, "\n".join(lines) + "\n"
    subject = f"📚 Kindleハイライト復習 {day}（{len(changes)}冊・{n_new}件）"
    lines += [f"新しいハイライト {n_new}件・メモの追加/更新 {n_memo}件", RULE, ""]
    for i, c in enumerate(changes, 1):
        lines.append(f"【{i}】{c['title']}")
        for h in c["new"]:
            lines.append(f"\n・{h['text'] or '（本文なし・メモのみ）'}")
            if h["memo"]:
                lines.append(f"  💬 {h['memo']}")
            lines.append(f"  📍 Location {h['loc']}  {h['url']}")
        for h in c["memo_updates"]:
            lines.append(f"\n・（メモを追加/更新）{h['text'][:80]}{'…' if len(h['text']) > 80 else ''}")
            lines.append(f"  💬 {h['memo']}")
            lines.append(f"  📍 Location {h['loc']}  {h['url']}")
        lines += ["", RULE, ""]
    lines += cards_section(cards_report)
    lines.append(footer)
    return subject, "\n".join(lines) + "\n"
