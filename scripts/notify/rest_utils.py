"""
PostgREST(Supabase) 共通の小さなヘルパー。

PostgREST は1リクエストあたり最大1000件しか返さないため、ページングせずに1回の GET で
済ませると残りが黙って欠落する。行数が増えるテーブルは fetch_all_rows で全件を読む。

接続情報は呼び出しのたびに環境変数から読む(テストで差し替えられるようにするため)。
"""

import os
import time

import requests

SUPABASE_PAGE_SIZE = 1000
MAX_PAGES = 1000  # 暴走防止(100万行)。通常は到達しない
# 読み取りの再試行の待ち秒数(要素数が再試行の回数)。回数と間隔だけで決め、時刻は見ない
RETRY_DELAYS = (2, 5)


def supabase_url() -> str:
    return os.environ.get("SUPABASE_URL", "")


def supabase_headers() -> dict:
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    headers = {"apikey": key}
    # 新形式の鍵(sb_...)は JWT ではないので apikey だけで送る。旧形式は従来どおり Bearer も付ける
    if not key.startswith("sb_"):
        headers["Authorization"] = f"Bearer {key}"
    return headers


def describe_error(e: Exception) -> str:
    """例外を「種類＋HTTPステータス」だけの短い文字列にする。
    例外メッセージには URL(プロジェクト識別子や銘柄コードの一覧)や値が含まれうるため、
    公開ログにはそのまま出さない。"""
    resp = getattr(e, "response", None)
    status = getattr(resp, "status_code", None)
    if status is not None:
        return f"{type(e).__name__}(HTTP {status})"
    return type(e).__name__


def get_with_retry(url: str, label: str, **kwargs) -> requests.Response:
    """GET を、接続エラー・タイムアウト・429・5xx のときだけ再試行する(GET なので副作用はない)。
    最後の応答はそのまま返す(呼び出し側が raise_for_status する)。label はログ用(URL は出さない)。"""
    for delay in RETRY_DELAYS:
        try:
            resp = requests.get(url, **kwargs)
            if resp.status_code != 429 and resp.status_code < 500:
                return resp
            reason = f"HTTP {resp.status_code}"
        except (requests.ConnectionError, requests.Timeout,
                requests.exceptions.ChunkedEncodingError) as e:
            reason = type(e).__name__
        print(f"[WARN] 読み取りを再試行します({label}: {reason})")
        time.sleep(delay)
    return requests.get(url, **kwargs)


def rest_get(table: str, params: dict, *, timeout: int = 30) -> list[dict]:
    """GET 1回分(件数が1000を超えないことが分かっている読み取り用)。"""
    resp = get_with_retry(f"{supabase_url()}/rest/v1/{table}", table,
                          headers=supabase_headers(), params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def fetch_all_rows(table: str, params: dict, *, timeout: int = 60) -> list[dict]:
    """PostgREST の Range ヘッダーでページングしながら全件取得する。

    ページングには安定した並び順が必須なので、params に "order" が無い呼び出しは
    ValueError にする。返却件数がページサイズ未満なら最終ページと判断する。
    """
    if not params or not params.get("order"):
        raise ValueError("fetch_all_rows には order 指定が必須です(ページングの安定性のため)")

    url = f"{supabase_url()}/rest/v1/{table}"
    all_rows: list[dict] = []
    start = 0
    for _ in range(MAX_PAGES):
        page_headers = supabase_headers()
        page_headers["Range-Unit"] = "items"
        page_headers["Range"] = f"{start}-{start + SUPABASE_PAGE_SIZE - 1}"
        resp = get_with_retry(url, table, headers=page_headers, params=params, timeout=timeout)
        if resp.status_code == 416 and start > 0:
            break  # 範囲外(行数がちょうどページサイズの倍数だった場合に返す実装がある)
        resp.raise_for_status()
        page = resp.json()
        all_rows.extend(page)
        if len(page) < SUPABASE_PAGE_SIZE:
            break
        start += SUPABASE_PAGE_SIZE
    else:
        raise RuntimeError("fetch_all_rows: ページ数が上限を超えました")
    return all_rows
