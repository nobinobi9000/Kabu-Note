"""
自前の送信 API(api/push/send)の呼び出し。VAPID 鍵は API 側だけが持つ。
ログに出すのは HTTP ステータスと件数だけ(応答の本文は出さない)。
"""

import os
from typing import NamedTuple

import requests

from rest_utils import describe_error

# 送信 API の実行上限(60秒)より長く待つ
SEND_TIMEOUT_SECONDS = 70

_COUNT_KEYS = ("sent", "failed", "blocked", "expired", "skipped")


class SendResult(NamedTuple):
    ok: bool    # HTTP 2xx かつ ok=true(全件成功)
    sent: int   # HTTP 2xx の応答が示す送信できた件数。分からなければ 0


def send(notifications: list[dict]) -> SendResult:
    """ok=false でも sent>0 なら一部は届いている(呼び出し側は記録して全員への再送を防ぐ)。"""
    url = os.environ.get("PUSH_SEND_API_URL", "")
    secret = os.environ.get("CRON_SECRET", "")
    if not url or not secret:
        print("【エラー】PUSH_SEND_API_URL / CRON_SECRET が未設定のため送信できません")
        return SendResult(False, 0)
    try:
        resp = requests.post(
            url,
            json={"signals": notifications, "count": len(notifications)},
            headers={"Authorization": f"Bearer {secret}"},
            timeout=SEND_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
        status = resp.status_code
        result = resp.json()
        counts = {k: result[k] for k in _COUNT_KEYS if type(result.get(k)) is int}
        ok = 200 <= status < 300 and result.get("ok") is True
    except Exception as e:
        print(f"[Push] 送信失敗: {describe_error(e)}")
        return SendResult(False, 0)
    print(f"[Push] 送信結果: HTTP {status} "
          + " ".join(f"{k}={v}" for k, v in counts.items()))
    if ok and counts.get("sent") == 0:
        print("【警告】送信できた端末が0件です(通知を ON にした端末があるか確認してください)")
    sent = counts.get("sent", 0) if 200 <= status < 300 else 0
    return SendResult(ok, sent)
