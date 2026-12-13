"""
有料会員(account_entitlements.plan が basic / premium)向けの障害通知メール(Resend)。

RESEND_API_KEY または RESEND_FROM_EMAIL が未設定ならスキップして警告を出す。
受信者は配信の許可リストにも従う。宛先どうしが見えないよう1件ずつ送る。
ユーザーID・メールアドレスはログに出さない。
"""

import os

import requests

from audience import Audience
from rest_utils import (describe_error, fetch_all_rows, get_with_retry, supabase_headers,
                        supabase_url)


def _fetch_emails(audience: Audience) -> list[str]:
    rows = fetch_all_rows("account_entitlements",
                          {"select": "id", "plan": "in.(basic,premium)", "order": "id.asc"},
                          timeout=30)
    user_ids = [row["id"] for row in rows if audience.allows(row["id"])]

    emails: list[str] = []
    for i, uid in enumerate(user_ids, start=1):
        try:
            r = get_with_retry(f"{supabase_url()}/auth/v1/admin/users/{uid}", "auth-users",
                               headers=supabase_headers(), timeout=15)
            r.raise_for_status()
            email = r.json().get("email")
            if email:
                emails.append(email)
        except Exception as e:
            print(f"  [WARN] {i}件目のメールアドレス取得失敗: {describe_error(e)}")
    return emails


def send_failure_email(reason: str, audience: Audience) -> int:
    """送れた件数を返す。失敗しても例外を出さない(バッチを止めない)。"""
    api_key = os.environ.get("RESEND_API_KEY", "")
    sender = os.environ.get("RESEND_FROM_EMAIL", "")
    if not api_key or not sender:
        print("[WARN] RESEND_API_KEY / RESEND_FROM_EMAIL 未設定 → 障害通知メールをスキップします")
        return 0
    try:
        emails = _fetch_emails(audience)
    except Exception as e:
        print(f"[Email] 宛先の取得に失敗: {describe_error(e)}")
        return 0
    if not emails:
        print("[INFO] メールの対象者がいないためスキップします")
        return 0

    delivered = 0
    for email in emails:
        try:
            resp = requests.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "from":    sender,
                    "to":      [email],
                    "subject": "【Kabu Note】本日のシグナル配信について",
                    "text":    f"本日はスクリーニングデータの準備が完了しなかったため、"
                               f"シグナル配信を見送りました（{reason}）。",
                },
                timeout=30,
            )
            resp.raise_for_status()
            delivered += 1
        except Exception as e:
            print(f"[Email] 送信失敗: {describe_error(e)}")
    print(f"[Email] 障害通知メール: {delivered}/{len(emails)} 件送信")
    return delivered
