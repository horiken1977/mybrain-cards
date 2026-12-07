"""新しい本のタグの案（語彙の一覧からだけ選ぶ）。

元：kindle-highlights の `.sync/kindle_tags.py`（`load_vocab`・`build_prompt`・`validate`・`suggest_tags`）と
`.sync/sync.py` の `book_tags`。失敗は例外にせず空の一覧を返す（タグは付かなくても同期は止めない）。

ファイルと環境変数は読まない。語彙は文字列（`.sync/tags_vocab.txt` の中身）、鍵は引数で受け取る。
Claude API を呼ぶ取り出し口（`opener`）は差し替えられる（試験はネットワークに出ない）。
失敗の原因は標準エラーに1行出す：HTTP の番号か、例外の型の名前（鍵の値は出さない）。
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request

MODEL = os.environ.get("KINDLE_TAGS_MODEL") or "claude-haiku-5-5"
API_URL = "https://api.anthropic.com/v1/messages"
MAX_TAGS = 5
MAX_HIGHLIGHT_CHARS = 6000


def parse_vocab(text):
    """tags_vocab.txt の中身（`大分類/小分類`・タブ・説明の1行ずつ）から {タグ: 説明} を順に取る。空や None は空。"""
    out = {}
    for ln in (text or "").splitlines():
        if not ln.strip() or ln.startswith("#"):
            continue
        tag, _, desc = ln.partition("\t")
        tag = tag.strip()
        if "/" in tag and tag not in out:
            out[tag] = desc.strip()
    return out


def build_prompt(title, author, highlights, vocab):
    text = "\n".join(f"- {h}" for h in highlights)[:MAX_HIGHLIGHT_CHARS]
    return (
        "次の本に付けるタグを、下の語彙の一覧からだけ選んでください。\n"
        f"- 1冊に最大{MAX_TAGS}個。主題に合うものだけ。一覧にない語は作らない。\n"
        "- 答えは JSON の配列だけ（例: [\"AI/エージェント\", \"IT/クラウド\"]）。説明は書かない。\n\n"
        f"書名: {title}\n著者: {author}\n\nハイライト:\n{text}\n\n"
        "語彙の一覧（タグ: 説明）:\n" + "\n".join(
            f"{t}: {vocab[t]}" if isinstance(vocab, dict) and vocab.get(t) else t for t in vocab)
    )


def validate(answer, vocab):
    """答えの文字列から、語彙にあるタグだけを重複なく最大5個取る。壊れていれば空。"""
    if not isinstance(answer, str):
        return []
    m = re.search(r"\[.*\]", answer, re.S)
    if not m:
        return []
    try:
        arr = json.loads(m.group(0))
    except ValueError:
        return []
    if not isinstance(arr, list):
        return []
    allowed = set(vocab)
    out = []
    for t in arr:
        if isinstance(t, str) and t in allowed and t not in out:
            out.append(t)
        if len(out) >= MAX_TAGS:
            break
    return out


def _warn(msg):
    """失敗の原因を標準エラーに1行出す（キーの値は出さない）。"""
    print("kindle_tags: " + msg.replace("\n", " "), file=sys.stderr)


def suggest_tags(title, author, highlights, vocab, api_key, model=MODEL, timeout=60, opener=None):
    """Claude API に1回聞いて、語彙のタグの案を返す。キーか語彙がなければ呼ばずに空。
    `opener` は `urllib.request.urlopen` と同じ形（試験で差し替える）。"""
    if not api_key or not vocab:
        return []
    opener = opener or urllib.request.urlopen
    body = json.dumps({
        "model": model,
        "max_tokens": 4000,
        "messages": [{"role": "user", "content": build_prompt(title, author, highlights, vocab)}],
    }).encode("utf-8")
    req = urllib.request.Request(API_URL, data=body, method="POST", headers={
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    })
    try:
        with opener(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        blocks = data.get("content", []) or []
        text = "".join(c.get("text", "") for c in blocks if c.get("type") == "text")
        stop_reason = data.get("stop_reason")
        types = [c.get("type") for c in blocks]
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            detail = ""
        _warn(f"HTTP {e.code} {detail}")
        return []
    except Exception as e:
        _warn(f"{type(e).__name__}: {str(e)[:200]}")
        return []
    tags = validate(text, vocab)
    if not tags:
        if not text.strip():
            _warn(f"答えの本文が空: stop_reason={stop_reason} content={types}")
            return tags
        _warn(f"答えが語彙に当たらなかった: {text[:200]}")
    return tags


def book_tags(title, author, highlights, vocab_text, api_key, model=MODEL, opener=None):
    """新しい本のタグの案（語彙のタグだけ）。キーがない・語彙が空・失敗のときは空。
    元 `sync.book_tags` の、環境変数とファイルの読みを引数（`api_key`・`vocab_text`）に替えたもの。"""
    if not api_key:
        return []
    try:
        vocab = parse_vocab(vocab_text)
        texts = [h["text"] for h in highlights if h["text"]]
        return list(suggest_tags(title, author, texts, vocab, api_key, model, opener=opener))
    except Exception:
        return []
