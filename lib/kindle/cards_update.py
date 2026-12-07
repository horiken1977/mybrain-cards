"""増えたハイライトから cards のカードを更新する部分（Kindle 同期の段2）。

元：cards の `scripts/kindle_update.py`（`card_info`・`follow_card`・`ask_claude`・`render_card`・`build_new_cards`・
`recent_books`・`main` の A〜E）。選び方・書き方は元のまま（試験で元と同じ結果を確かめた）。
設計：`.claude/flows/20261204_vercel-only-design/設計書_cards.md` §5-2 の段2。

元は `CARDS_DIR` と kindle のフォルダをファイルの一覧と読み出しで直接読み、`anthropic` の SDK で Claude を呼んでいた。
ここでは次に替えた（このファイルはファイルも環境変数も読まず、書かない）：
- カードの中身 `{ファイル名: 文字列}`・kindle の md の中身 `{ファイル名: 文字列}` を引数で受け取る
- 書く予定の中身は戻り値の `writes`（`{ファイル名: 文字列}`）で返す。書くのは受け口の側（Contents API）
- Claude の呼び出しは `ask` という関数を引数で受け取る（`claude_ask` が標準ライブラリだけで呼ぶ。試験は偽物を渡す）
- カード部品（`scripts/lib.py`）は `card_lib` として受け取る（受け口が読み込む。根の `lib/` フォルダと名前がぶつかるため）
"""
import datetime as dt
import json
import os
import re
import unicodedata
import urllib.error
import urllib.request

MODEL = "claude-sonnet-5-5"  # scripts/kindle_update.py:43
API_URL = "https://api.anthropic.com/v1/messages"
BETA = "server-side-fallback-2026-07-01"  # scripts/kindle_update.py の betas（SDK がヘッダー anthropic-beta にする）
MAX_CARDS_PER_BOOK = 3
RECENT_WINDOWS = (365, 183)
LH_RE = re.compile(r"^last_highlighted:\s*(\d{4}-\d{2}-\d{2})\s*$")
MAX_QUOTE_CHARS = 120  # 「約100字まで」に少し余裕を持たせた上限
MEMO_RE = re.compile(r"^- 自分のメモ（location (\d+)）：(.*)$", re.M)
SRC_RE = re.compile(r"原本：`raw/kindle/(.+?)`")


def nfc(s):
    return unicodedata.normalize("NFC", s)


def squash(s):
    return re.sub(r"\s+", "", s)


def one_line(s):
    return " / ".join(l.strip() for l in s.splitlines() if l.strip())


# ---------------------------------------------------------------- カードを読む
def evidence_section(body):
    m = re.search(r"## 根拠\n(.*?)(?=\n## )", body, re.S)
    return m.group(1) if m else ""


def card_info(card, card_lib):
    ev = evidence_section(card["body"])
    return {
        "card": card,
        "title": card_lib.title(card),
        "book": card_lib.book_name(card),
        "src": [nfc(s) for s in SRC_RE.findall(ev)],
        "locs": list(dict.fromkeys(re.findall(r"location=(\d+)", ev))),
        "quotes": [l[2:].strip() for l in ev.split("\n") if l.startswith("> ")],
        "memos": dict(MEMO_RE.findall(ev)),
    }


def quote_in(quote, text):
    """カードの引用は … で語を飛ばしてよい。どの断片もハイライトの中にある。"""
    parts = [p for p in re.split(r"…|\.\.\.", quote) if squash(p)]
    return bool(parts) and all(squash(p) in squash(text) for p in parts)


def evidence_highlights(info, hls):
    """loc -> そのカードが引用しているハイライト（見つからなければ None）。"""
    out = {}
    for loc in info["locs"]:
        at_loc = [h for h in hls if h["loc"] == loc]
        hit = next((h for h in at_loc if any(quote_in(q, h["text"]) for q in info["quotes"])), None)
        if hit is None and len(at_loc) == 1 and not info["quotes"]:
            hit = at_loc[0]
        out[loc] = hit
    return out


# ------------------------------------------------------------- A / B: 追いかける
def follow_card(info, hls):
    """(新しいカードの文字列 または None, [メモを直した loc], [問題の文]) を返す。"""
    text, updates, problems = info["card"]["raw"], [], []
    ev_hls = evidence_highlights(info, hls)
    for loc, h in ev_hls.items():
        if h is None:
            if not any(x["loc"] == loc for x in hls):
                problems.append(f"Location {loc} のハイライトが Notion にない（削除された可能性）")
            else:
                problems.append(f"根拠の引用が Location {loc} のハイライトに見つからない（本文が変わった可能性）")
            continue
        memo = one_line(h["memo"])
        if not memo or squash(memo) == squash(info["memos"].get(loc, "")):
            continue
        line = f"- 自分のメモ（location {loc}）：{memo}"
        if loc in info["memos"]:
            text = re.sub(rf"^- 自分のメモ（location {loc}）：.*$", lambda _: line, text, count=1, flags=re.M)
        else:
            text = text.replace("\n原本：`", f"\n{line}\n\n原本：`", 1)
        updates.append(loc)
    return (text if updates else None), updates, problems


# ---------------------------------------------------------- C: 新しいカード
SYSTEM = """あなたは読書の定着のための「アイデアカード」を作る係です。
1冊の本のハイライト（とその人のメモ）から、カードにするアイデアを選び、主張の下書きを書きます。
カードは本人が毎朝の想起テストで使います。主張は本人があとで自分の言葉に直すので、下書きで構いません。

規則：
- 作るのは最大 {slots} 枚。ハイライトが少ない・カードにする価値のあるアイデアが少ないときは、少なくてよい（0枚も可）
- 選ぶ優先順位：①本人のメモ付きのハイライト（メモは本人の関心の表れ） ②本の中心的な主張 ③他の本のカードと繋がる論点
- 既存カード（一覧を渡す）と同じ論点は避ける。同じ本のカードとも重ならないようにする
- title：アイデアの一言（日本語20字前後。ファイル名になるので / \\ : * ? " < > | を使わない）
- quote：根拠のハイライト本文から、要点だけを一字一句そのまま抜き出す（{max_quote}字以内。言い換え・要約・語の追加はしない。途中を省くときは … を使う）
- loc：その quote を抜き出したハイライトの Location（渡した値をそのまま）
- claim：主張の下書き1〜2文。本の主張を、本人が自分の仕事・生活で使える形で言い切る
- tags：1〜2個。既存のタグ一覧にあるものを優先する
- book：本の短い書名（副題・レーベル・括弧書きを除く。例「経営を見る眼」「スタンフォード式 最高の睡眠」）"""

SCHEMA = {
    "type": "object",
    "properties": {
        "book": {"type": "string"},
        "cards": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "loc": {"type": "string"},
                    "quote": {"type": "string"},
                    "claim": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["title", "loc", "quote", "claim", "tags"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["book", "cards"],
    "additionalProperties": False,
}


class ClaudeError(Exception):
    """Claude API の失敗。status は HTTP の番号（通信の失敗・応答の形の誤りは None）。本文・鍵は入れない。"""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def build_user_prompt(title, candidates, book_cards, all_titles, tag_vocab):
    hl_lines = []
    for h in candidates:
        memo = f"\n  本人のメモ：{one_line(h['memo'])}" if h["memo"] else ""
        hl_lines.append(f"- Location {h['loc']}：{h['text'] or '（本文なし）'}{memo}")
    same_book = "\n".join(f"- {t}" for t in book_cards) or "（なし）"
    return (f"# 本\n{title}\n\n# 候補のハイライト\n" + "\n".join(hl_lines) +
            f"\n\n# この本の既存カード\n{same_book}\n\n# 他の本の既存カード（論点の重複を避ける）\n" +
            "、".join(all_titles) + "\n\n# 既存のタグ一覧\n" + "、".join(tag_vocab))


def claude_ask(api_key, opener=None, timeout=100):
    """`ask(title, candidates, slots, book_cards, all_titles, tag_vocab) -> {"book", "cards"}` を返す。
    元 `ask_claude` と同じ指示・同じ形式（SDK を使わず、標準ライブラリだけで POST する）。
    失敗は ClaudeError（HTTP の番号か None。本文・鍵は入れない）。"""
    opener = opener or urllib.request.urlopen

    def ask(title, candidates, slots, book_cards, all_titles, tag_vocab):
        body = json.dumps({
            "model": MODEL,
            "max_tokens": 16000,
            "fallbacks": "default",
            "system": SYSTEM.format(slots=slots, max_quote=MAX_QUOTE_CHARS),
            "messages": [{"role": "user",
                          "content": build_user_prompt(title, candidates, book_cards, all_titles, tag_vocab)}],
            "output_config": {"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
        }).encode("utf-8")
        req = urllib.request.Request(API_URL, data=body, method="POST", headers={
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "anthropic-beta": BETA,
            "content-type": "application/json",
        })
        try:
            with opener(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise ClaudeError("Claude が %d を返した" % e.code, status=e.code) from None
        except Exception as e:  # noqa: BLE001  通信の失敗・JSON の誤り。型の名前だけ
            raise ClaudeError("Claude を呼べない（%s）" % type(e).__name__) from None
        stop = data.get("stop_reason")
        if stop == "refusal":
            raise ClaudeError("Claude が断った", status=None)
        if stop == "max_tokens":
            raise ClaudeError("Claude の答えが途中で切れた（max_tokens）", status=None)
        try:
            text = next(b["text"] for b in data["content"] if b.get("type") == "text")
            return json.loads(text)
        except (StopIteration, KeyError, TypeError, ValueError):
            raise ClaudeError("Claude の答えが読めない", status=None) from None

    return ask


def safe_title(t):
    return re.sub(r'[\\/:*?"<>|]', "・", nfc(t)).strip()


def render_card(title, book, tags, claim, quote, h, src, today):
    memo = f"- 自分のメモ（location {h['loc']}）：{one_line(h['memo'])}\n\n" if h["memo"] else ""
    return (
        "---\n"
        f"title: {title}\n"
        "type: card\n"
        f'book: "[[entities/{book}]]"\n'
        "status: 未履修\n"
        "priority: 高\n"  # 読んだ直後の本を、翌朝の補完の問いに先に出すため
        "last_reviewed:\n"
        f"next_review: {today}\n"
        "streak: 0\n"
        f"tags: [{', '.join(tags)}]\n"
        "---\n\n"
        f"## 主張\n\n{claim.strip()}\n\n（AIの下書き。初回の /recall で自分の言葉に直す）\n\n"
        f"## 根拠\n\n> {quote}\n\n[Kindle location {h['loc']}]({h['url']})\n\n{memo}"
        f"原本：`raw/kindle/{src}`\n\n"
        "## なぜ自分に重要か\n\n（未記入：初回の /recall で自分の言葉で1行書く）\n\n"
        "## 使う場面\n\n- （未記入：使う場面を初回の補完で書く）\n\n"
        "## 回答履歴\n"
    )


def build_new_cards(ask, src, book_title, candidates, slots, book, book_cards, all_titles, tag_vocab, today,
                    existing_names, log=None):
    """Claude に聞き、カードを1枚ずつ機械で確かめて [(ファイル名, 中身, 題, 本)] を返す。
    `all_titles`（今回作った分を含む全カードの題）は書き足す。`existing_names` は根にあるカードのファイル名の集合
    （元の `os.path.exists(CARDS_DIR/題.md)` の代わり。今回作った分は呼び出し側が足す）。
    `log(文)` は元の print の代わり（題は出してよい行き先にだけ渡す）。"""
    log = log or (lambda _msg: None)
    ans = ask(book_title, candidates, slots, book_cards, all_titles, tag_vocab)
    book = book or nfc(ans["book"]).strip() or book_title
    out, used_titles = [], {nfc(t) for t in all_titles}
    for c in ans["cards"][:slots]:
        title = safe_title(c["title"])
        quote = one_line(c["quote"]).strip("「」 ")
        loc = re.sub(r"\D", "", c["loc"])  # モデルが "Location 104" と答えることがある
        h = next((x for x in candidates if x["loc"] == loc and quote_in(quote, x["text"])), None)
        if not title or title in used_titles or (title + ".md") in existing_names:
            log("skip (title taken)")
            continue
        if h is None or len(quote) > MAX_QUOTE_CHARS:
            log("skip (quote not verbatim or too long)")
            continue
        tags = [t.strip() for t in c["tags"] if t.strip()][:2]
        out.append((title + ".md", render_card(title, book, tags, c["claim"], quote, h, src, today), title, book))
        used_titles.add(title)
        all_titles.append(title)
    return out


# ------------------------------------------------------- E: 直近の本
def read_last_highlighted(text):
    """md の中身の frontmatter の last_highlighted -> date（なければ None）。本文は見ない。"""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for line in lines[1:]:
        if line.strip() == "---":
            return None
        m = LH_RE.match(line)
        if m:
            try:
                return dt.date.fromisoformat(m.group(1))
            except ValueError:
                return None
    return None


def recent_books(kindle_texts, infos, today):
    """{"365": [本の名前], "183": [...]}。窓は今日から w 日以内（今日を含み、未来の日付は除く）。
    `kindle_texts` は {md のファイル名: 中身}。本の名前はカードの `book:`。ハイライトの日付は書かない。"""
    lh = {}
    for name, text in kindle_texts.items():
        if name.endswith(".md") and not name.startswith("."):
            lh[nfc(name)] = read_last_highlighted(text)
    out = {}
    for w in RECENT_WINDOWS:
        names = set()
        for info in infos:
            if info["book"] and any(lh.get(s) and 0 <= (today - lh[s]).days <= w for s in info["src"]):
                names.add(info["book"])
        out[str(w)] = sorted(names)
    return out


# --------------------------------------------------------------------- 全体
def update_cards(card_lib, cards_texts, raw, changed, kindle_texts, today, ask=None, backfill=False,
                 log=None, time_left=None):
    """元 `kindle_update.main` の A〜E。読むだけで、書く予定を返す。

    - `cards_texts`：根のカードの md `{ファイル名: 中身}`（`.md` 以外・`.` で始まるものは無視される）
    - `raw`：`highlights.load_raw(kindle_texts)` の結果
    - `changed`：`{nfc(ファイル名): {"title", "file", "new", "memo_updates"}}`（段1の変わり。メールの1冊分と同じ形）
    - `today`：日付（日本時間）。`ask`：Claude の関数（None なら C を飛ばす。元の `--no-ai`）
    - `time_left()`：残りの秒（省略可）。足りないときは Claude を呼ばず、report の error に書く
    戻り値：(writes {ファイル名: 中身}, report dict, recent dict)
    report は元の `cards_report.json` と同じ項目。recent は `{"updated": 日付, "windows": ...}`。
    """
    log = log or (lambda _msg: None)
    report = {"new_cards": [], "memo_updated": [], "needs_check": [], "swap_candidates": [], "error": ""}
    infos = [card_info(c, card_lib) for c in card_lib.load_all_cards(files=cards_texts)]
    writes = {}

    # A / B: どのカードも、原本のハイライトと突き合わせる
    needs_total = 0
    for info in infos:
        if not info["src"] or info["src"][0] not in raw:
            continue
        src = info["src"][0]
        text, memo_locs, problems = follow_card(info, raw[src])
        if text:
            writes[info["card"]["path"]] = text
            report["memo_updated"] += [{"title": info["title"], "loc": loc} for loc in memo_locs]
        needs_total += len(problems)
        if src in changed:  # メールに毎日同じ話が出ないよう、その日に変わった本だけ知らせる
            report["needs_check"] += [{"title": info["title"], "reason": p} for p in problems]
    report["needs_check_total"] = needs_total

    # 本ごとのカードの数（同じ本の2つの版は同じ `book:` を共有する）
    by_src, by_book = {}, {}
    for info in infos:
        by_book.setdefault(info["book"], []).append(info["title"])
        for s in info["src"]:
            by_src.setdefault(s, info["book"])
    used = {(s, loc) for i in infos for s in i["src"] for loc in i["locs"]}

    # C: どの本に、どのハイライトから新しいカードを作るか
    targets = []
    for src, hls in sorted(raw.items()):
        book = by_src.get(src)
        have = len(by_book.get(book, [])) if book else 0
        if not hls or have >= MAX_CARDS_PER_BOOK:
            continue
        if book is None:  # カードが1枚もない本（Claude が価値なしと見ることもある：変わったときだけ聞き直す）
            if src in changed or backfill:
                targets.append((src, None, hls, MAX_CARDS_PER_BOOK))
        elif src in changed:
            c = changed[src]
            fresh = [h for h in c["new"] + c["memo_updates"] if (src, h["loc"]) not in used]
            if fresh:
                targets.append((src, book, fresh, MAX_CARDS_PER_BOOK - have))

    tag_vocab = sorted({t.strip() for i in infos for t in i["card"]["fm"].get("tags", "").strip("[]").split(",")
                        if t.strip()})
    if targets and ask is not None:
        errors, all_titles = [], [i["title"] for i in infos]
        names = set(cards_texts)
        for src, book, candidates, slots in targets:
            title = changed.get(src, {}).get("title") or os.path.splitext(src)[0]
            if time_left is not None and time_left() <= 0:
                errors.append(f"{title}: 時間が足りず、新しいカードを作れなかった")
                continue
            log(f"new cards: slots {slots}, candidates {len(candidates)}")
            try:
                made = build_new_cards(ask, src, title, candidates, slots, book, by_book.get(book, []),
                                       all_titles, tag_vocab, today.isoformat(), names, log)
            except (ClaudeError, KeyError, TypeError, ValueError) as e:
                errors.append(f"{title}: {e}")
                log(f"error: {type(e).__name__} status={getattr(e, 'status', None)}")
                if getattr(e, "status", None) is not None:
                    report.setdefault("error_status", getattr(e, "status"))
                continue
            for fname, text, ctitle, cbook in made:
                writes[fname] = text
                names.add(fname)
                report["new_cards"].append({"title": ctitle, "book": cbook})
                by_book.setdefault(cbook, []).append(ctitle)
                by_src.setdefault(src, cbook)
        report["error"] = " ／ ".join(errors)
    elif targets:
        log("new cards skipped (no AI): %d" % len(targets))

    # D: すでに3枚ある本に、メモ付きの新しいハイライトが来た
    for src, c in changed.items():
        book = by_src.get(src)
        if book and len(by_book.get(book, [])) >= MAX_CARDS_PER_BOOK:
            for h in c["new"] + c["memo_updates"]:
                if h["memo"] and (src, h["loc"]) not in used:
                    report["swap_candidates"].append({"book": book, "loc": h["loc"], "memo": one_line(h["memo"])})

    # E: 直近の本（新しいハイライトがない晩も書く）
    recent = {"updated": today.isoformat(),
              "windows": recent_books(kindle_texts, infos, today)}
    return writes, report, recent
