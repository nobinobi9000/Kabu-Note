"""
配信台帳 kabu_note_deliveries の読み書き。件数だけを持ち、個人データは保存しない。

主キーは (target_date, kind)。
  kind="delivery"    target_date = データ基準日 S(個別通知を配信済み)
  kind="no_delivery" target_date = 期待取引日 T(「本日配信なし」を通知済み)
scope="allowlist" の記録は、全員向けの実行では未配信として扱う。"all" は下げない。
route="sent" は Push を送った(一部失敗を含む)。route="none" は、delivery では該当通知0件、
no_delivery では「メールは送ったが Push は未達」(再実行で Push だけ再試行する)。

読み取り失敗は LedgerUnavailable(呼び出し側は配信を続け、警告と非ゼロ終了にする)。
書き込み失敗は record が False を返す(呼び出し側が警告と非ゼロ終了にする)。
"""

from datetime import datetime, timezone

import requests

from rest_utils import describe_error, rest_get, supabase_headers, supabase_url

TABLE = "kabu_note_deliveries"
KINDS = ("delivery", "no_delivery")
ROUTES = ("sent", "none")


class LedgerUnavailable(Exception):
    pass


def get(target_date: str, kind: str) -> dict | None:
    try:
        rows = rest_get(TABLE, {
            "select": "target_date,kind,route,notification_count,scope,resend_count",
            "target_date": f"eq.{target_date}",
            "kind": f"eq.{kind}",
            "limit": 1,
        })
    except Exception as e:
        raise LedgerUnavailable(describe_error(e)) from e
    return rows[0] if rows else None


def covers(row: dict | None, scope: str) -> bool:
    """記録 row があり、今回の範囲(scope)を配信済みとみなせるか。"""
    return bool(row) and (row.get("scope") == "all" or scope != "all")


def record(target_date: str, kind: str, route: str, count: int, scope: str,
           run_id: str | None, now: datetime, resend_count: int = 0) -> bool:
    if kind not in KINDS or route not in ROUTES:
        raise ValueError("kind / route が不正です")
    row = {
        "target_date":        target_date,
        "kind":               kind,
        "route":              route,
        "notification_count": int(count),
        "scope":              scope,
        "run_id":             run_id or None,
        "delivered_at":       now.astimezone(timezone.utc).isoformat(),
        "resend_count":       int(resend_count),
    }
    headers = supabase_headers()
    headers["Content-Type"] = "application/json"
    headers["Prefer"] = "resolution=merge-duplicates,return=minimal"
    try:
        resp = requests.post(f"{supabase_url()}/rest/v1/{TABLE}", headers=headers,
                             params={"on_conflict": "target_date,kind"}, json=row, timeout=30)
        resp.raise_for_status()
        return True
    except Exception as e:
        print(f"[WARN] 配信台帳の書き込みに失敗: {describe_error(e)}")
        return False
