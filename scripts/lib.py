"""Shared helpers for the cards/ recall automation (GitHub Actions)."""
import re
import glob
import hashlib
import html
import json
import os
import sys
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))

FM_RE = re.compile(r'^---\n(.*?)\n---\n(.*)$', re.DOTALL)

STATUS_ORDER = ["未履修", "要復習", "学習中", "要確認", "安定"]
INTERVAL_DAYS = {"要復習": 1, "学習中": 3, "要確認": 7, "安定": 30}
QTYPE_BY_STREAK = {0: "recall", 1: "apply", 2: "contrast", 3: "refute"}
QTYPE_LABEL = {"recall": "想起", "apply": "適用", "contrast": "対比・接続", "refute": "反証", "fill": "補完"}

# 補完の対象の節と、テンプレート（kindle_update.render_card・/card）が書く未記入の目印の行。
# api/grade.py と同じ判定（Vercel の関数は scripts/ を import しないので2か所に置き、tests でずれを防ぐ）
FIELD_SECTION = {"claim": "主張", "why": "なぜ自分に重要か", "scene": "使う場面"}
CLAIM_MARK = "（AIの下書き。初回の /recall で自分の言葉に直す）"
WHY_MARK = "（未記入：初回の /recall で自分の言葉で1行書く）"
SCENE_MARK = "（未記入：使う場面を初回の補完で書く）"
# /card の古い形の使う場面（もう作られない）。全履歴で使われた分類はこの3つだけ
OLD_SCENE_SUFFIX = "（具体的な状況は初回の /recall で追記）"
OLD_SCENE_CATEGORIES = ("部下・チーム", "顧客提案・商談", "自分自身")
OLD_SCENE_LINES = frozenset("- " + c + OLD_SCENE_SUFFIX for c in OLD_SCENE_CATEGORIES)
HEADING_RE = re.compile(r"^## (.+)$", re.M)


def today_jst():
    return datetime.now(JST).date()


def parse_scalar(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    return v


def load_card(path):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    return parse_card(path, text)


def parse_card(path, text):
    """中身の文字列から1枚のカードを作る（フォルダを読まない。Vercel の受け口は Contents API で読んだ中身を渡す）"""
    m = FM_RE.match(text)
    if not m:
        return None
    fm_text, body = m.group(1), m.group(2)
    fm = {}
    for line in fm_text.split("\n"):
        if not line.strip() or ":" not in line:
            continue
        key, _, val = line.partition(":")
        fm[key.strip()] = parse_scalar(val)
    return {"path": path, "fm": fm, "body": body, "raw": text}


def load_all_cards(cards_dir=".", files=None):
    """カードを読む。files（{ファイル名: 中身}）を渡すと、フォルダを読まずにその中身から作る（名前順。隠しファイルは読まない）"""
    if files is None:
        paths = sorted(glob.glob(os.path.join(cards_dir, "*.md")))
        loaded = [load_card(p) for p in paths]
    else:
        names = sorted(n for n in files if n.endswith(".md") and not n.startswith("."))
        loaded = [parse_card(n, files[n]) for n in names]
    return [c for c in loaded if c and c["fm"].get("type") == "card"]


def section_span(body, name):
    """(start, end) of the first `## <name>` section: from the line after the heading
    to the next `## ` heading (or the end). None if there is no such heading."""
    headings = list(HEADING_RE.finditer(body))
    for i, m in enumerate(headings):
        if m.group(1) == name:
            start = min(m.end() + 1, len(body))
            end = headings[i + 1].start() if i + 1 < len(headings) else len(body)
            return start, end
    return None


def is_mark_line(field, s):
    """`s` is one stripped line. True only for the template's own placeholder lines."""
    if field == "claim":
        return s == CLAIM_MARK
    if field == "why":
        return s == WHY_MARK
    return s == "- " + SCENE_MARK or s in OLD_SCENE_LINES


def pending_sections(body):
    """The fill fields whose section still has a placeholder line."""
    result = set()
    for field, name in FIELD_SECTION.items():
        span = section_span(body, name)
        if span is None:
            continue
        if any(is_mark_line(field, line.strip()) for line in body[span[0]:span[1]].split("\n")):
            result.add(field)
    return result


def is_unfilled(card):
    """未記入＝主張・なぜ自分に重要か・使う場面のどれかの節に、テンプレートの目印の行が残っている（採点APIと同じ判定）"""
    return bool(pending_sections(card["body"]))


def days_overdue(card):
    nr = card["fm"].get("next_review", "").strip()
    if not nr:
        return 0
    try:
        d = datetime.strptime(nr, "%Y-%m-%d").date()
    except ValueError:
        return 0
    return (today_jst() - d).days


def is_due(card):
    if card["fm"].get("status") == "未履修":
        return True
    return days_overdue(card) >= 0


PRIORITY_RANK = {"高": 0, "中": 1, "低": 2}
# 回答履歴の1行目（日付・型・点数・合否）。新しい行ほど上にあるので、findall の先頭が最新（api/grade.py の HIST_RE と同じ形）
HIST_RE = re.compile(r"^- (\d{4}-\d{2}-\d{2}) \| ([^|\n]+?) \| ([^|\n]*?) \| ([^|\n]*?) \|", re.M)


def last_failed(card):
    """直近の採点ありの回答が不合格か。補完とテストの回答は飛ばす。
    不合格のカードを翌日いちばん先に出すために使う（2026-10-04〜、ToDo B-4）"""
    for _, qtype, _, verdict in HIST_RE.findall(card["body"]):
        verdict = verdict.strip()
        if qtype.strip() == "補完" or "テスト" in verdict:
            continue
        return verdict == "不合格"
    return False


def parse_history(card):
    """回答履歴の採点あり（合格・不合格が付いた）行から (採点の回数, 合格の回数) を返す。
    補完とテストの回答は数えない（last_failed と同じ扱い）。ToDo B-4"""
    graded = passed = 0
    for _, qtype, _, verdict in HIST_RE.findall(card["body"]):
        verdict = verdict.strip()
        if qtype.strip() == "補完" or "テスト" in verdict:
            continue
        if verdict in ("合格", "不合格"):
            graded += 1
            passed += verdict == "合格"
    return graded, passed


def pass_rate(card):
    """正答率（0〜1）。採点の履歴がないカードは 1.0 とし、正答率で前に出さない"""
    graded, passed = parse_history(card)
    return passed / graded if graded else 1.0
# 補完（未記入カードの記入）は1日この数まで。残りは採点ありの問いに回す（リポジトリ変数 RECALL_FILL_LIMIT で変更可）
MAX_FILL_PER_DAY = int(os.environ.get("RECALL_FILL_LIMIT", "1"))


# 直近の本を先に出す（案 B。リポジトリ変数 RECALL_RECENT_WINDOW が 365 か 183 のときだけ。未設定・ほかの値は今の並び）。
# 本の一覧は Kindle の更新が毎晩書く recent_books.json（{"updated": "YYYY-MM-DD", "windows": {"365": [本の名前], "183": [...]}}）。
# 一覧が無い・読めない・作った日が RECENT_MAX_AGE_DAYS 日より前のときは使わず、今の並びのままにする
RECENT_WINDOWS = ("365", "183")
RECENT_MAX_AGE_DAYS = 3
RECENT_BOOKS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "recent_books.json")


def recent_books(today=None, books_json=None):
    """直近の本の名前の集合を返す。使わないとき（変数なし・一覧なし・壊れ・古い）は None（理由をログに1行出す）。
    books_json に recent_books.json の中身を渡すと、ファイルを読まずにその中身を使う"""
    window = os.environ.get("RECALL_RECENT_WINDOW", "").strip()
    if not window:
        return None
    if window not in RECENT_WINDOWS:
        print(f"recent: RECALL_RECENT_WINDOW={window!r} は 365・183 以外なので今の並びのまま", file=sys.stderr)
        return None
    try:
        if books_json is None:
            with open(RECENT_BOOKS_PATH, encoding="utf-8") as f:
                books_json = f.read()
        data = json.loads(books_json)
        updated = datetime.strptime(data["updated"], "%Y-%m-%d").date()
        books = data["windows"][window]
        if not isinstance(books, list) or not all(isinstance(b, str) for b in books):
            raise ValueError("windows の中身が本の名前の一覧ではない")
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"recent: 一覧 recent_books.json を使えないので今の並びのまま（{type(e).__name__}: {e}）", file=sys.stderr)
        return None
    age = ((today or today_jst()) - updated).days
    if age > RECENT_MAX_AGE_DAYS:
        print(f"recent: 一覧の作った日 {updated} が古い（{age}日前）ので今の並びのまま", file=sys.stderr)
        return None
    print(f"recent: 窓 {window}日の直近の本 {len(books)}冊を先に並べる（一覧 {updated}）", file=sys.stderr)
    return set(books)


# スキップ（2026-11-15〜、フロー .claude/flows/20261115_cards-skip.md）：api/grade.py の apply_skip が書く行の型と合否
SKIP_LABEL = "スキップ"


def is_skipped(card, today=None):
    """回答履歴の最新の行がスキップで、次回確認日が今日より後なら True（補完・採点の両方の候補から外す）。
    期限が来たら、補完のカードは補完に、採点のカードは期限到来として戻る"""
    rows = HIST_RE.findall(card["body"])
    if not rows or rows[0][1].strip() != SKIP_LABEL:
        return False
    nr = card["fm"].get("next_review", "").strip()
    try:
        d = datetime.strptime(nr, "%Y-%m-%d").date()
    except ValueError:
        return False
    return d > (today or today_jst())


def select_cards(cards, limit=3, recent_json=None):
    """Pick up to `limit` (card, qtype) pairs for today, never two from the same
    book. At most MAX_FILL_PER_DAY unfilled cards (fill) come first, then due
    cards: those whose last graded answer failed first, then lower pass rate, then priority /
    overdue days. If there are not enough due cards,
    the remaining slots go to further fill questions. If too few books are
    available, fewer questions are returned rather than repeating a book."""
    def prio(c):
        return PRIORITY_RANK.get(c["fm"].get("priority"), 1)

    recent = recent_books(books_json=recent_json)
    cards = [c for c in cards if not is_skipped(c)]

    def rec(c):
        # 直近の本のカードを先に（recent が None なら全部 0 で並びは変わらない）
        return 0 if recent is None or book_name(c) in recent else 1

    # 補完の候補は、自分のメモが付いたハイライトを根拠に持つカードを先に出す
    unfilled = sorted([c for c in cards if is_unfilled(c)],
                      key=lambda c: (rec(c), prio(c), 0 if "自分のメモ" in c["body"] else 1))
    # 期限到来の採点の問いは、前回不合格のカードを先に（翌日に確実に出し直す）、続いて正答率の低い順、priority・超過日数の順
    due = sorted([c for c in cards if not is_unfilled(c) and is_due(c)],
                 key=lambda c: (rec(c), 0 if last_failed(c) else 1, pass_rate(c), prio(c), -days_overdue(c)))
    candidates = [(c, "fill") for c in unfilled] + [(c, qtype_for(c)) for c in due]

    picked = []
    used_books = set()
    fills = 0
    for card, qtype in candidates:
        if len(picked) >= limit:
            break
        book = book_name(card)
        if book in used_books:
            continue
        if qtype == "fill":
            if fills >= MAX_FILL_PER_DAY:
                continue
            fills += 1
        picked.append((card, qtype))
        used_books.add(book)

    # 採点ありの問いが足りない日は、空いた枠を補完の問いで埋める
    for card in unfilled:
        if len(picked) >= limit:
            break
        book = book_name(card)
        if book in used_books or any(card is c for c, _ in picked):
            continue
        picked.append((card, "fill"))
        used_books.add(book)
    return picked


def qtype_for(card):
    streak = 0
    try:
        streak = int(card["fm"].get("streak", "0"))
    except ValueError:
        pass
    return QTYPE_BY_STREAK.get(streak, "refute")


def book_name(card):
    b = card["fm"].get("book", "")
    return b.replace('"', "").replace("[[entities/", "").replace("]]", "").strip()


def title(card):
    return card["fm"].get("title", os.path.splitext(os.path.basename(card["path"]))[0])


def claim(card):
    m = re.search(r"## 主張\n\n(.+?)\n\n", card["body"], re.DOTALL)
    return m.group(1).strip() if m else ""


def evidence(card):
    m = re.search(r"## 根拠\n\n(.+?)\n\n(?:原本|##)", card["body"], re.DOTALL)
    return m.group(1).strip() if m else ""


def other_card_for_contrast(card, all_cards, today=None):
    """対比の問いの相手。記入済みで別の本のカードから、カードの名前と日付で決まる1枚を選ぶ
    （同じ日に作り直しても同じ相手、日が変わると別の相手）。候補がなければ None。
    2026-10-09 まで名前順の先頭の1枚を返していたため、どのカードも同じ1枚と比べていた（ToDo B-4）"""
    book = book_name(card)
    others = sorted((c for c in all_cards
                     if c["path"] != card["path"] and not is_unfilled(c) and book_name(c) != book),
                    key=lambda c: os.path.basename(c["path"]))
    if not others:
        return None
    key = f"{(today or today_jst()).isoformat()}|{os.path.basename(card['path'])}"
    return others[int(hashlib.sha256(key.encode("utf-8")).hexdigest(), 16) % len(others)]


def write_frontmatter(card, updates):
    fm = card["fm"]
    fm.update(updates)
    lines = ["---"]
    for key in ["title", "type", "book", "status", "priority", "last_reviewed", "next_review", "streak", "tags"]:
        val = fm.get(key, "")
        if key == "book":
            lines.append(f'book: "{val}"' if val else "book:")
        elif key == "tags":
            lines.append(f"tags: {val}" if val.startswith("[") else f"tags: [{val}]")
        else:
            lines.append(f"{key}: {val}")
    lines.append("---")
    new_fm = "\n".join(lines)
    return new_fm + "\n" + card["body"]


def append_history(body, date, qtype_label, score, verdict, note):
    marker = "## 回答履歴\n"
    idx = body.rfind(marker)
    line = f"\n- {date} | {qtype_label} | {score} | {verdict} | {note}"
    if idx == -1:
        return body.rstrip("\n") + f"\n\n{marker}{line}\n"
    insert_at = idx + len(marker)
    return body[:insert_at] + line + body[insert_at:]


def advance_status(status):
    i = STATUS_ORDER.index(status) if status in STATUS_ORDER else 0
    return STATUS_ORDER[min(i + 1, len(STATUS_ORDER) - 1)]


def regress_status(status):
    i = STATUS_ORDER.index(status) if status in STATUS_ORDER else 0
    return STATUS_ORDER[max(i - 1, 0)]


def next_review_after_pass(new_status, prev_status):
    """api/grade.py と同じ決まり：安定は、初めて上がったときは30日後、安定のまま合格したら60日後"""
    days = INTERVAL_DAYS.get(new_status, 1)
    if new_status == "安定" and prev_status == "安定":
        days = 60
    return (today_jst() + timedelta(days=days)).isoformat()


# 問いの型ごとの文と回答の軸（api/grade.py の SCORE_LABELS と同じ並び）。scripts/select_and_post.py から移した
QUESTION_TEXT = {
    "recall": "本を見ずに、この考えを自分の言葉で説明してください。",
    "apply": "今週の実際の場面を1つ挙げ、その場面でこの考えをどう使うか説明してください。",
    "contrast": "この考えと、下の別の考え方がどこで対立・補完するかを説明してください。",
    "refute": "この考えが成り立たない場面を1つ挙げて説明してください。",
}

# 回答の軸（型ごと。問いの本文・比較対象のあとに付ける）
ANSWER_AXES = {
    "recall": "①正確さ ②具体例 ③適用条件 ④次の行動",
    "apply": "①場面 ②使い方（何をどうするか） ③適用条件 ④次の行動",
    "contrast": "①対立・補完する点 ②具体例 ③どちらが効く条件 ④次の行動",
    "refute": "①成り立たない場面 ②理由 ③それでも使える範囲 ④次の行動",
}


def build_question_entry(card, qtype, all_cards):
    entry = {
        "card": os.path.basename(card["path"]),
        "qtype": qtype,
        "title": html.escape(title(card)),
        "book": html.escape(book_name(card)),
    }
    if qtype == "fill":
        entry["claim_draft"] = html.escape(claim(card))
        entry["fields"] = ["claim", "why", "scene"]
    else:
        text = QUESTION_TEXT[qtype]
        if qtype == "contrast":
            other = other_card_for_contrast(card, all_cards)
            if other:
                text += f"\n\n比較対象：「{title(other)}」（{book_name(other)}） — {claim(other)}"
            else:
                text += "\n\n（比較対象がまだないため、代わりに：この考えが役立たない場面も1つ挙げてください）"
        text += f"\n\n回答の軸：{ANSWER_AXES[qtype]}"
        entry["text"] = html.escape(text)
        entry["fields"] = ["text"]
    return entry
