"""
ユーザーの保有銘柄・ウォッチリストと、基準日 S のスナップショットの突合。

個別の通知は本人の端末にだけ送る。閾値はユーザー自身が入力した値だけを使い、
判定ロジックは全ユーザー共通。このモジュールはログを出さない
(公開ログに個人データが混ざらないようにするため。件数は main がまとめて出す)。
"""

from datetime import date, timedelta

import messages
from rest_utils import fetch_all_rows, rest_get

SELL_FLAG_KEYS = list(messages.SELL_SIGNAL_LABELS.keys())

# 連続日数・前日比の算出に遡る日数(休場日を挟んでも直近2週間分は含まれる)
SELL_FLAG_HISTORY_LOOKBACK_DAYS = 20


def fetch_user_code_map() -> dict[str, dict[str, set]]:
    """{user_id: {"watchlist", "holdings", "trading_holdings"}}。
    trading_holdings は holdings のうち is_long_term=false の部分集合で、売り側条件の通知は
    これだけを対象にする。急落と取得不可は全保有が対象。"""
    user_map: dict[str, dict[str, set]] = {}

    def _ensure(uid):
        user_map.setdefault(uid, {"watchlist": set(), "holdings": set(), "trading_holdings": set()})

    for row in fetch_all_rows("watchlist", {"select": "user_id,code", "order": "id.asc"}, timeout=30):
        uid = row["user_id"]
        _ensure(uid)
        user_map[uid]["watchlist"].add(str(row["code"]))

    for row in fetch_all_rows("holdings", {"select": "user_id,code,is_long_term", "order": "id.asc"},
                              timeout=30):
        uid  = row["user_id"]
        code = str(row["code"])
        _ensure(uid)
        user_map[uid]["holdings"].add(code)
        if not row.get("is_long_term"):
            user_map[uid]["trading_holdings"].add(code)

    return user_map


def fetch_sell_flag_history(codes: set[str], snapshot_date: str) -> dict[str, list[dict]]:
    """S から遡った直近日数ぶんの成立状況を {code: [S以前の行, ...](新しい順)} で返す。
    窓は S 基準で、起動時刻には依存しない。"""
    if not codes:
        return {}
    cutoff = (date.fromisoformat(snapshot_date)
              - timedelta(days=SELL_FLAG_HISTORY_LOOKBACK_DAYS)).isoformat()
    rows = fetch_all_rows(
        "screener_stock_snapshots",
        {
            "select":        ",".join(["code", "snapshot_date"] + SELL_FLAG_KEYS),
            "code":          f"in.({','.join(sorted(codes))})",
            # 同じ列への2条件(下限・上限)は、同名パラメータを2回送る形で表現する
            "snapshot_date": [f"gte.{cutoff}", f"lte.{snapshot_date}"],
            "fetch_success": "eq.true",
            "order":         "code.asc,snapshot_date.desc",
        },
        timeout=30,
    )
    history: dict[str, list[dict]] = {}
    for row in rows:
        history.setdefault(row["code"], []).append(row)
    return history


def compute_sell_flag_trend(history_rows: list[dict], flags: list[str],
                            snapshot_date: str | None = None) -> dict:
    """1銘柄の履歴(新しい順)から、連続日数と前日との比較を返す。
    先頭行が S でない履歴は使わない。
    戻り値: {"days": {...}, "trend": (今日の成立数, 前日の成立数, ラベル) | None, "capped": {...}}"""
    if snapshot_date is not None and (
            not history_rows or history_rows[0].get("snapshot_date") != snapshot_date):
        history_rows = []

    days: dict[str, int] = {}
    capped: set[str] = set()
    for flag in flags:
        streak = 0
        broke = False
        for row in history_rows:
            if row.get(flag):
                streak += 1
            else:
                broke = True
                break
        days[flag] = max(streak, 1)
        if history_rows and not broke:
            capped.add(flag)  # 窓の全行で成立 → 実際の日数は窓の外まで続いている可能性

    trend = None
    if len(history_rows) >= 2:
        today_count = sum(1 for f in SELL_FLAG_KEYS if history_rows[0].get(f))
        prev_count  = sum(1 for f in SELL_FLAG_KEYS if history_rows[1].get(f))
        if today_count > prev_count:
            label = "悪化"
        elif today_count < prev_count:
            label = "改善"
        else:
            label = "変化なし"
        trend = (today_count, prev_count, label)

    return {"days": days, "trend": trend, "capped": capped}


def build_sell_notifications(user_map: dict, candidates: list[dict], snapshot_date: str) -> list[dict]:
    sell_by_code: dict[str, tuple[dict, list[str]]] = {}
    for c in candidates:
        flags = [k for k in SELL_FLAG_KEYS if c.get(k)]
        if flags:
            sell_by_code[c["code"]] = (c, flags)

    trading_codes_all = {code for codes in user_map.values() for code in codes["trading_holdings"]}
    history = fetch_sell_flag_history(trading_codes_all & sell_by_code.keys(), snapshot_date)
    trend_by_code = {
        code: compute_sell_flag_trend(history.get(code, []), flags, snapshot_date)
        for code, (_, flags) in sell_by_code.items()
    }

    notifications: list[dict] = []
    for user_id, codes in user_map.items():
        for code in codes["trading_holdings"]:
            if code in sell_by_code:
                candidate, flags = sell_by_code[code]
                info = trend_by_code.get(code, {})
                notifications.append(messages.build_sell_notification(
                    candidate, flags, user_id=user_id,
                    flag_days=info.get("days"),
                    trend=info.get("trend"),
                    flag_capped=info.get("capped"),
                ))
    return notifications


def _pct(value):
    return float(value) if value is not None else None


def fetch_holdings_cost_map() -> dict[str, dict[str, dict]]:
    """{user_id: {code: {cost_price, take_profit_pct, stop_loss_pct, is_long_term}}}"""
    rows = fetch_all_rows(
        "holdings",
        {"select": "user_id,code,cost_price,take_profit_pct,stop_loss_pct,is_long_term",
         "order": "id.asc"},
        timeout=30,
    )
    cost_map: dict[str, dict[str, dict]] = {}
    for row in rows:
        cost_map.setdefault(row["user_id"], {})[str(row["code"])] = {
            "cost_price":      float(row["cost_price"]),
            "take_profit_pct": _pct(row.get("take_profit_pct")),
            "stop_loss_pct":   _pct(row.get("stop_loss_pct")),
            "is_long_term":    bool(row.get("is_long_term")),
        }
    return cost_map


def fetch_pnl_alert_thresholds() -> dict[str, dict]:
    """一括設定のあるユーザー {user_id: {take_profit_pct, stop_loss_pct}}。"""
    rows = fetch_all_rows(
        "pnl_alert_settings",
        {"select": "user_id,take_profit_pct,stop_loss_pct", "order": "user_id.asc"},
        timeout=30,
    )
    return {
        row["user_id"]: {
            "take_profit_pct": _pct(row.get("take_profit_pct")),
            "stop_loss_pct":   _pct(row.get("stop_loss_pct")),
        }
        for row in rows
    }


def build_pnl_alert_notifications(cost_map: dict, thresholds: dict,
                                  price_by_code: dict) -> list[dict]:
    """銘柄ごとの設定を優先し、無ければ一括設定を使う。is_long_term の銘柄は対象外。"""
    notifications: list[dict] = []
    for user_id, holdings in cost_map.items():
        default = thresholds.get(user_id)
        for code, h in holdings.items():
            if h.get("is_long_term"):
                continue
            cost_price = h["cost_price"]
            price = price_by_code.get(code)
            if price is None or cost_price <= 0:
                continue

            up = h["take_profit_pct"] if h["take_profit_pct"] is not None else (
                default["take_profit_pct"] if default else None)
            down = h["stop_loss_pct"] if h["stop_loss_pct"] is not None else (
                default["stop_loss_pct"] if default else None)
            if up is None and down is None:
                continue

            pnl_rate = (price - cost_price) / cost_price * 100
            if up is not None and pnl_rate >= up:
                direction, threshold_pct = "up", up
            elif down is not None and pnl_rate <= -down:
                direction, threshold_pct = "down", down
            else:
                continue
            notifications.append(messages.build_pnl_alert_notification(
                code, price, pnl_rate, threshold_pct, direction, user_id=user_id))
    return notifications


def fetch_fetch_status_for_codes(snapshot_date: str, codes: set[str]) -> dict[str, bool]:
    if not codes:
        return {}
    rows = rest_get("screener_stock_snapshots", {
        "select": "code,fetch_success",
        "snapshot_date": f"eq.{snapshot_date}",
        "code": f"in.({','.join(sorted(codes))})",
    })
    return {row["code"]: bool(row["fetch_success"]) for row in rows}


def fetch_crash_alert_codes(snapshot_date: str, codes: set[str]) -> list[dict]:
    """指定コードのうち、screener が急落と判定した銘柄。"""
    if not codes:
        return []
    return rest_get("screener_stock_snapshots", {
        "select": "code,name,close_price,pct_change_1d",
        "snapshot_date": f"eq.{snapshot_date}",
        "code": f"in.({','.join(sorted(codes))})",
        "crash_alert_1d": "eq.true",
    })


def build_danger_alert_notifications(user_map: dict, crash_rows: list[dict]) -> list[dict]:
    """保有銘柄の急落は、保有目的の設定に関係なく通知する。ウォッチリストは対象外。"""
    crash_by_code = {r["code"]: r for r in crash_rows}
    notifications: list[dict] = []
    for user_id, codes in user_map.items():
        for code in codes["holdings"]:
            if code in crash_by_code:
                row = crash_by_code[code]
                notifications.append(messages.build_danger_alert_notification(
                    {
                        "code":          row.get("code", code),
                        "name":          row.get("name"),
                        "price":         row.get("close_price"),
                        "pct_change_1d": row.get("pct_change_1d"),
                    },
                    user_id=user_id,
                ))
    return notifications


def build_data_unavailable_notifications(user_map: dict, fetch_status: dict[str, bool]) -> list[dict]:
    """監視銘柄のうち、当日データ取得に失敗した銘柄を通知する。"""
    notifications: list[dict] = []
    for user_id, codes in user_map.items():
        for code in codes["watchlist"] | codes["holdings"]:
            if fetch_status.get(code) is False:
                notifications.append(messages.build_data_unavailable_notification(
                    code, user_id=user_id, held=code in codes["holdings"]))
    return notifications


def collect_notifications(user_map: dict, candidates: list[dict], snapshot_date: str) -> list[dict]:
    """全ユーザー分の個別通知(手仕舞い → 損益 → 取得不可 → 急落 の順)。"""
    notifications = build_sell_notifications(user_map, candidates, snapshot_date)

    price_by_code = {c["code"]: (c.get("current_price") or c.get("price")) for c in candidates}
    notifications += build_pnl_alert_notifications(
        fetch_holdings_cost_map(), fetch_pnl_alert_thresholds(), price_by_code)

    interested = {c for codes in user_map.values() for c in (codes["watchlist"] | codes["holdings"])}
    notifications += build_data_unavailable_notifications(
        user_map, fetch_fetch_status_for_codes(snapshot_date, interested))

    held = {c for codes in user_map.values() for c in codes["holdings"]}
    notifications += build_danger_alert_notifications(
        user_map, fetch_crash_alert_codes(snapshot_date, held))
    return notifications
