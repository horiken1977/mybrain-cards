#!/usr/bin/env python3
"""見張り：今朝（JST）の想起テストの知らせ（Issue）が作られているかを確かめ、なければ知らせる。

- 今日の Issue（題に「想起テスト <日付>」を含む）があれば、何もしない。
- なければ、GitHub の Issue を1つ作る（題「見張り：…」。本文は日付だけ）。通知が本人に届く。
- 値（トークン・宛先）は表示しない。gh は GH_TOKEN（Actions の GITHUB_TOKEN）と GH_REPO で動く。
"""
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))
TITLE_PREFIX = "想起テスト"


def today_jst(now=None):
    return (now or datetime.now(JST)).astimezone(JST).strftime("%Y-%m-%d")


def find_notice(runner, day):
    proc = runner(["gh", "issue", "list", "--state", "all", "--limit", "10", "--json", "title",
                   "--search", "%s %s in:title" % (TITLE_PREFIX, day)],
                  stdout=subprocess.PIPE, text=True, check=True)
    items = json.loads(proc.stdout or "[]")
    return any(TITLE_PREFIX in i.get("title", "") and day in i.get("title", "") for i in items)


def open_alert(runner, day):
    title = "見張り：今朝（%s）の想起テストの知らせが届いていない" % day
    body = "今日の知らせ（想起テストの Issue）が、見張りの時刻までに作られていません。\n" \
           "Actions の daily-question と Vercel の cron の実行を確かめてください。手動の起動は Actions の画面から。\n"
    runner(["gh", "issue", "create", "--title", title, "--body", body],
           stdout=subprocess.PIPE, text=True, check=True)


def main(runner=subprocess.run, now=None) -> int:
    day = today_jst(now)
    try:
        if find_notice(runner, day):
            print("watchdog: %s の知らせあり" % day)
            return 0
        open_alert(runner, day)
        print("watchdog: %s の知らせがなく、見張りの Issue を作った" % day)
        return 0
    except (subprocess.CalledProcessError, OSError, ValueError) as e:
        print("watchdog: 確かめられなかった（%s）" % type(e).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
