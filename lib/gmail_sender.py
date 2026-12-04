"""Gmail API（gmail.send）で1通送る部品。標準ライブラリだけで書く。

正本はこのファイル。cards（90.mybrain/cards）と exam（99.Others/exam-card-web）の
lib/gmail_sender.py には同じ内容を同期する（sync.py で同期し、--check でずれを見る）。

鍵は値をコードに書かない。環境変数の名前だけを使う：
  GMAIL_CLIENT_ID・GMAIL_CLIENT_SECRET・GMAIL_REFRESH_TOKEN
"""

import base64
import email.message
import json
import os
import urllib.error
import urllib.parse
import urllib.request

TOKEN_URL = "https://oauth2.googleapis.com/token"
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
TIMEOUT_SECONDS = 10

ENV_CLIENT_ID = "GMAIL_CLIENT_ID"
ENV_CLIENT_SECRET = "GMAIL_CLIENT_SECRET"
ENV_REFRESH_TOKEN = "GMAIL_REFRESH_TOKEN"


class GmailError(Exception):
    """送れなかったことを表す。message に理由（値は含めない）を入れる。"""


class SendUnknown(GmailError):
    """送信の要求が timeout などで終わり、届いたかわからない。自動ではやり直さない。"""


def build_raw(sender, to, subject, body_text):
    """MIME のメールを作り、Gmail API の raw（base64url）にする。"""
    msg = email.message.EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body_text, charset="utf-8")
    return base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")


def _post(url, data, headers, opener):
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with opener(req, timeout=TIMEOUT_SECONDS) as res:
            return res.status, res.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def get_access_token(client_id, client_secret, refresh_token, opener=urllib.request.urlopen):
    """refresh token から access token を取る。失敗したら GmailError（1回だけ取り直す）。"""
    form = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode("ascii")
    last = None
    for _ in range(2):
        try:
            status, body = _post(TOKEN_URL, form,
                                 {"Content-Type": "application/x-www-form-urlencoded"}, opener)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = GmailError(f"token の取得で通信に失敗（{type(e).__name__}）")
            continue
        if status == 200:
            try:
                return json.loads(body)["access_token"]
            except (ValueError, KeyError):
                last = GmailError("token の応答が読めない")
                continue
        last = GmailError(f"token の取得が {status}")
    raise last


def send_mail(to, subject, body_text, sender=None, env=None, opener=urllib.request.urlopen):
    """1通送る。戻り値は Gmail のメッセージ ID。

    - token の取り直しだけ1回やり直す（get_access_token が担当）。
    - 送信そのものの timeout は自動でやり直さず、SendUnknown を投げる（呼び出し側が「送信は不明」と記録する）。
    - sender を省略したら環境変数 MAIL_FROM を使う。
    """
    env = os.environ if env is None else env
    missing = [n for n in (ENV_CLIENT_ID, ENV_CLIENT_SECRET, ENV_REFRESH_TOKEN) if not env.get(n)]
    if missing:
        raise GmailError("鍵の環境変数がない：" + ", ".join(missing))
    sender = sender or env.get("MAIL_FROM")
    if not sender:
        raise GmailError("送信元（MAIL_FROM）がない")

    token = get_access_token(env[ENV_CLIENT_ID], env[ENV_CLIENT_SECRET], env[ENV_REFRESH_TOKEN], opener)
    payload = json.dumps({"raw": build_raw(sender, to, subject, body_text)}).encode("utf-8")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        status, body = _post(SEND_URL, payload, headers, opener)
    except (TimeoutError, OSError) as e:
        raise SendUnknown(f"送信が途中で終わった（{type(e).__name__}）。届いたかは不明") from e
    if status != 200:
        raise GmailError(f"送信が {status}")
    try:
        return json.loads(body)["id"]
    except (ValueError, KeyError) as e:
        raise SendUnknown("送信の応答が読めない。届いたかは不明") from e
