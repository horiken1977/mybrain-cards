"""Kindle の md の読み解きと、Notion の本のページから md を作る部分。

元：kindle-highlights の `.sync/sync.py`（`parse_file`・`existing_files`・`parse_quote`・`render_highlight`・
`hl_key`・`safe_name`・`new_frontmatter`・`set_last_highlighted`・日付の関数・`main` の本ごとの差分）と、
cards の `scripts/kindle_update.py` の `load_raw`。読み方・書き方は元のまま（試験で元と同じ結果を確かめた）。

ファイルは読まない・書かない。中身の文字列は引数で受け取り、書く中身は戻り値で返す（書くのは受け口の側）。
"""
import datetime as dt
import re
import unicodedata

JST = dt.timezone(dt.timedelta(hours=9))
# Notion の last_edited_time は分に丸められるので、前回の時刻から少し重ねて読む（元 `sync.OVERLAP`）。
OVERLAP = dt.timedelta(minutes=10)

FM_RE = re.compile(r"\A---\n(.*?)\n---\n", re.S)
# 既存の md の1ハイライト（Memo: か、古い Comment:）
HL_RE = re.compile(
    r"> (?P<text>.*?)  \n>   \n> _Tags: (?P<tags>.*?)  \n> (?:Memo|Comment):(?P<memo>.*?)_ ?\[  \n"
    r"> <u>_Location: (?P<loc>\d+)_</u>\]\((?P<url>[^)\n]*)\)\n?",
    re.S,
)
META_RE = re.compile(r"^\s*(Tags|Memo|Comment|Location)\s*:\s*(.*)$", re.I)


# ------------------------------------------------------------ Notion のページ
def prop_text(page, name):
    p = page["properties"].get(name) or {}
    kind = p.get("type")
    if kind == "title":
        return "".join(t["plain_text"] for t in p["title"])
    if kind == "rich_text":
        return "".join(t["plain_text"] for t in p["rich_text"])
    if kind == "url":
        return p.get("url") or ""
    return ""


def _to_jst_date(value):
    """日付・日時・文字（2026-10-10 / 2026/10/10 / ISO 日時）-> 日本時間の date。読めなければ None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    v = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        return dt.date.fromisoformat(v)
    try:
        d = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        m = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", v)
        if not m:
            return None
        try:
            return dt.date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            return None
    if d.tzinfo is not None:
        d = d.astimezone(JST)
    return d.date()


def _prop_dates(p):
    """プロパティ1つ -> 日付の候補の一覧（日付・文字・数式・ロールアップ・作成/更新日時）。"""
    if not isinstance(p, dict):
        return []
    kind = p.get("type")
    if kind == "date":
        d = p.get("date") or {}
        return [_to_jst_date(d.get("end") or d.get("start"))]
    if kind in ("rich_text", "title"):
        return [_to_jst_date("".join(t.get("plain_text", "") for t in p.get(kind, [])))]
    if kind in ("created_time", "last_edited_time"):
        return [_to_jst_date(p.get(kind))]
    if kind == "formula":
        f = p.get("formula") or {}
        return _prop_dates({"type": f.get("type"), f.get("type"): f.get(f.get("type"))}) \
            if f.get("type") in ("date", "string") else []
    if kind == "rollup":
        r = p.get("rollup") or {}
        if r.get("type") == "date":
            return _prop_dates({"type": "date", "date": r.get("date")})
        if r.get("type") == "array":
            return [d for item in r.get("array", []) for d in _prop_dates(item)]
        if r.get("type") == "string":
            return [_to_jst_date(r.get("string"))]
    if kind == "string":
        return [_to_jst_date(p.get("string"))]
    return []


def prop_date(page, name):
    """本のページの日付のプロパティ -> 日本時間の date（なければ None）。複数あれば一番新しい。"""
    found = [d for d in _prop_dates((page.get("properties") or {}).get(name)) if d]
    return max(found) if found else None


def latest_date(pages, name="LastHighlighted"):
    """同じ題の複数ページ -> 新しい方の日付（どれも値がなければ None）。"""
    found = [d for d in (prop_date(p, name) for p in pages) if d]
    return max(found) if found else None


def page_title(page):
    """本のページの題。`Title` がなければ、型が title のプロパティを使う（元 `main` の題の取り方）。"""
    return prop_text(page, "Title") or next(
        ("".join(t["plain_text"] for t in v["title"]) for v in page["properties"].values()
         if v.get("type") == "title"), "")


# ------------------------------------------------------------- 変換
def set_last_highlighted(fm, date):
    """frontmatter（--- 行を含む）に last_highlighted: を足す・置き換える。7項目のあと（末尾）に置く。
    値がなければ何も書かない（今ある行も残す）。frontmatter がなければそのまま返す。"""
    if date is None or not fm:
        return fm
    line = f"last_highlighted: {date.isoformat()}\n"
    cur = re.compile(r"^last_highlighted:.*\n", re.M)
    if cur.search(fm):
        return cur.sub(lambda m: line, fm, count=1)
    return fm[: -len("---\n")] + line + "---\n" if fm.endswith("\n---\n") else fm


def parse_quote(block):
    """Notion の quote ブロック -> ハイライトの dict。Kindle の Location がなければ None。
    本文のないブロックも残す（メモだけのものがある）。"""
    rich = block.get("quote", {}).get("rich_text", [])
    full = "".join(t.get("plain_text", "") for t in rich)
    url = next((t.get("href") for t in rich if t.get("href") and "location=" in t.get("href")), "")
    text_lines, meta = [], {"tags": "", "memo": "", "loc": ""}
    in_meta = False
    for line in full.split("\n"):
        m = META_RE.match(line)
        if m:
            in_meta = True
            key = m.group(1).lower()
            meta["memo" if key == "comment" else ("loc" if key == "location" else key)] = m.group(2).strip()
        elif not in_meta:
            text_lines.append(line)
    loc = re.sub(r"\D", "", meta["loc"]) or (re.search(r"location=(\d+)", url or "") or [None, ""])[1]
    text = " ".join(l.strip() for l in text_lines if l.strip())
    if not loc:
        return None
    return {"text": text, "tags": meta["tags"], "memo": meta["memo"], "loc": loc, "url": url or ""}


def render_highlight(h):
    memo = f" {h['memo']}_" if h["memo"] else "_ "
    return (f"> {h['text']}  \n>   \n> _Tags: {h['tags']}  \n> Memo:{memo}[  \n"
            f"> <u>_Location: {h['loc']}_</u>]({h['url']})\n")


def parse_text(text):
    """既存の md の中身（文字列）-> (frontmatter の文字列（--- 行を含む）, [ハイライト])。
    元 `sync.parse_file(path)` の、ファイルを読む部分を引数に替えたもの。"""
    m = FM_RE.match(text)
    fm = m.group(0) if m else ""
    body = text[len(fm):]
    hls = [{"text": x["text"], "tags": x["tags"], "memo": x["memo"].strip(),
            "loc": x["loc"], "url": x["url"]} for x in HL_RE.finditer(body)]
    return fm, hls


def hl_key(h):
    """ハイライトの鍵：Kindle の Location と本文（空白は無視）。"""
    return (h["loc"], re.sub(r"\s+", "", h["text"]))


def nfc(s):
    return unicodedata.normalize("NFC", s)


def safe_name(title):
    title = nfc(title).strip()
    return re.sub(r'[\\/:*?"<>|]', "_", title)


def existing_files(names):
    """根のファイル名の一覧 -> {NFC にした本の題: ファイル名}。元 `sync.existing_files` の、`os.listdir` を
    引数に替えたもの。`.md` で、`.` で始まらないものだけ。"""
    out = {}
    for name in names:
        if name.endswith(".md") and not name.startswith("."):
            out[nfc(name[:-3])] = name
    return out


def load_raw(texts):
    """{ファイル名: md の中身} -> {NFC にしたファイル名: [ハイライト]}。
    元 `kindle_update.load_raw(kindle_dir, parse_file)` の、listdir とファイルの読みを引数に替えたもの。"""
    raw = {}
    for name, text in texts.items():
        if name.endswith(".md") and not name.startswith("."):
            raw[nfc(name)] = parse_text(text)[1]
    return raw


def new_frontmatter(page, title, tags=(), today=None):
    """新しい本の frontmatter。`today` は日付（省略なら今日の日本時間）。"""
    today = (today or dt.datetime.now(JST).date()).isoformat()
    # mybrain の raw のテンプレート（90.mybrain/docs/wiki-schema.md）の7項目の順。
    # タグは同期の中で語彙表から付ける（付かなければ空で、ingest が付ける）。description と
    # source（Amazon の URL に直す）は ingest で付ける
    tag_lines = "".join(f'  - "{t}"\n' for t in tags)
    return ("---\n"
            f"title: {title}\n"
            f"source: {prop_text(page, 'LinkToBookNotionZ')}\n"
            f"author: {prop_text(page, 'Author')}\n"
            "published:\n"
            f"created: {today}\n"
            "description:\n"
            f"tags:\n{tag_lines}---\n")


# ------------------------------------------------- Notion の行 -> 本ごとの md
def group_pages(pages, all_pages=None):
    """同じ題のページが2つある本があるので、題ごとに束ねる。
    -> {safe_name(題): {"title": 題, "pages": [ページ]}}（題が空のページは捨てる）。
    `all_pages` を渡すと（前回の時刻から読んだときの全件）、編集された題の兄弟のページを足して束ねを完全にする。"""
    groups = {}
    for p in pages:
        title = page_title(p)
        if title.strip():
            groups.setdefault(safe_name(title), {"title": title.strip(), "pages": []})["pages"].append(p)
    if all_pages is not None and groups:
        for p in all_pages:
            t = prop_text(p, "Title")
            k = safe_name(t) if t else None
            if k in groups and all(p["id"] != q["id"] for q in groups[k]["pages"]):
                groups[k]["pages"].append(p)
    return groups


def collect_highlights(blocks_per_page):
    """1冊の、ページごとのブロックの一覧（ページの順）-> ハイライトの一覧。quote のブロックだけを見る。

    Kindle の Location は粗いので、別々のハイライトが1つの Location を分け合うことがある。
    そのためハイライトは Location だけでなく（Location, 本文）で見分ける。本文のないメモだけのブロックは、
    同じ Location の一番新しいハイライトのものとして扱う。"""
    hls, seen, latest_at_loc = [], {}, {}
    for blocks in blocks_per_page:
        for b in blocks:
            if b.get("type") != "quote":
                continue
            h = parse_quote(b)
            if not h:
                continue
            if h["text"]:
                old = seen.get(hl_key(h))
                if old is None and (h["loc"], "") in seen:  # メモだけのブロックが先に来ていた
                    old = seen.pop((h["loc"], ""))
                    old["text"], old["tags"] = h["text"], h["tags"] or old["tags"]
                    seen[hl_key(old)] = old
            else:
                old = latest_at_loc.get(h["loc"])
            if old is not None:  # 同じハイライトの2回目（本文とメモだけのブロック、または2つのページ）
                if h["url"] and not old["url"]:
                    old["url"] = h["url"]
                if h["memo"] and h["memo"] not in old["memo"]:
                    old["memo"] = f"{old['memo']} / {h['memo']}" if old["memo"] else h["memo"]
                continue
            seen[hl_key(h)] = h
            latest_at_loc[h["loc"]] = h
            hls.append(h)
    return hls


def plan_book(title, pages, blocks_per_page, existing_text, suggest_tags=None, today=None, filename=None):
    """1冊分の「書く予定」を作る。読むのも書くのもしない。

    - `existing_text`：その本の今の md の中身（根になければ None。読んだ sha は呼び出し側が控える）
    - `suggest_tags(title, author, highlights)`：新しい本のタグの案を返す関数（省略なら空）。
      Claude API を呼ぶ関数（`tags.book_tags` を包んだもの）は呼び出し側が渡す
    - `filename`：その本の md のファイル名（根にある実際の名前。省略なら `safe_name(題).md`）。`change` の `file` に入る
    戻り値：本を飛ばすとき（md がなく、ハイライトもない）は None。そうでなければ dict：
      content … 書く予定の md の中身
      write   … 書く必要があるか（ハイライトがあり、今の中身と違う）
      is_new  … 今の md がない新しい本か
      new・memo_updates・removed … 今の md との差（removed は鍵の一覧）
      change  … `build_mail` に渡す1冊分（new か memo_updates があるとき。なければ None）
      last_highlighted … frontmatter の日付の文字（なければ None。呼び出し側のログ用）
    元 `sync.main` の本ごとの部分（`:410-467`）と同じ判定。"""
    hls = collect_highlights(blocks_per_page)
    is_new = existing_text is None
    if not is_new:
        fm, old = parse_text(existing_text)
    else:
        if not hls:
            return None
        page0 = pages[0]
        tags = list(suggest_tags(title, prop_text(page0, "Author"), hls)) if suggest_tags else []
        fm, old = new_frontmatter(page0, title, tags, today), []
    fm = set_last_highlighted(fm, latest_date(pages))
    old_by_key = {hl_key(h): h for h in old}
    seen = {hl_key(h) for h in hls}
    new = [h for h in hls if hl_key(h) not in old_by_key]
    memo_updates = [h for h in hls if hl_key(h) in old_by_key and h["memo"]
                    and h["memo"] != old_by_key[hl_key(h)]["memo"]]
    removed = [k for k in old_by_key if k not in seen]
    content = fm + "\n" + "".join(render_highlight(h) for h in hls)
    lh = re.search(r"^last_highlighted: (\S+)$", fm, re.M)
    return {
        "content": content,
        "write": bool(hls) and content != existing_text,
        "is_new": is_new,
        "new": new,
        "memo_updates": memo_updates,
        "removed": removed,
        "change": ({"title": title, "file": filename or safe_name(title) + ".md",
                    "new": new, "memo_updates": memo_updates} if new or memo_updates else None),
        "last_highlighted": lh[1] if lh else None,
    }
