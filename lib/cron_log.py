"""定時の受け口が出すログ1行の部品（cron_common.md §1 の「起動の記録」。設計書_cards.md §6）。

形：`<頭>: utc=<UTC> jst=<JST> status=<HTTP の番号> result=<結果の短い名前>[ key=value ...]`
頭は `cards-morning`・`cards-watchdog`・`kindle-sync` の3つ。手本は 99.Others/cron-hello-test/api/cron.py の `done`。
成功・失敗・認証の失敗も含め、1回の要求につき1行。

守ること（試験は `tests/test_cron_log.py`）
- 問い・答え・宛先・本の題名・鍵の値は渡さない。渡すのは HTTP の番号・結果の名前・件数・誤りの種類（例外の型の名前）だけ。
- 1行に収める。空白・改行・`=` などが紛れても、行が割れたり別の項目に見えたりしないよう `_` に置き換える。
- ログを出す処理が要求を落とさない（ここでは例外を投げない）。
- 標準ライブラリだけ。`/api` の外に置き、受け口が `sys.path` に足して読む（`lib/gmail_sender.py` と同じ置き方）。
"""
from __future__ import annotations

import re
import sys
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))

_UNSAFE = re.compile(r"[^A-Za-z0-9_.,:+@/-]")
_KEY_UNSAFE = re.compile(r"[^a-z0-9_]")


def _clean(value, limit=120):
    """1項目の値を、空白なし・1行・`=` なしの文字に直す（長すぎれば切る）。"""
    text = _UNSAFE.sub("_", str(value))
    return text[:limit] if text else "-"


def format_line(prefix, status, result, now, extra=None):
    """ログ1行の文字列を返す（出力はしない）。now はタイムゾーンつきの受けた時刻。

    status は HTTP の番号（int にできなければ 0）。result は結果の短い名前（`dry-run`・`unauthorized` など）。
    extra は `{key: value}`（順番どおり）。値が None の項目は出さない。
    """
    if now.tzinfo is None:  # 時刻の部品が naive を渡しても UTC として扱う
        now = now.replace(tzinfo=timezone.utc)
    utc = now.astimezone(timezone.utc)
    jst = now.astimezone(JST)
    try:
        code = int(status)
    except (TypeError, ValueError):
        code = 0
    parts = [
        "%s:" % _clean(prefix),
        "utc=%s" % utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "jst=%s" % jst.isoformat(timespec="seconds"),
        "status=%d" % code,
        "result=%s" % _clean(result),
    ]
    for key, value in (extra or {}).items():
        if value is None:
            continue
        parts.append("%s=%s" % (_KEY_UNSAFE.sub("_", str(key).lower()) or "x", _clean(value)))
    return " ".join(parts)


def log_line(prefix, status, result, now=None, extra=None, stream=None):
    """1行を標準出力に出して、その文字列を返す。出力に失敗しても例外は投げない。

    Vercel のログは標準出力・標準エラーのどちらも拾うが、成功も同じ場所に出すので標準出力にする
    （手本 cron-hello-test と同じ）。now を省けば今の時刻。
    """
    line = format_line(prefix, status, result, now or datetime.now(timezone.utc), extra)
    try:
        print(line, file=stream or sys.stdout, flush=True)
    except Exception:  # noqa: BLE001  ログのために要求を落とさない
        pass
    return line
