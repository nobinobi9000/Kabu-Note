"""
screener の日次スナップショットの読み取りと鮮度ガード。

銘柄データは screener が作ったスナップショットを読むだけで、独自の取得はしない。
基準日はスナップショットの取引日 S。期待する取引日 T は、起動側が指定した
expected_snapshot_date を優先し、未指定ならカレンダーから求める。S<T は不合格。
休場日カレンダーは T の算出(未指定時)と診断の警告にだけ使う。
"""

from datetime import date, datetime, time as dtime, timedelta, timezone

import jpholiday

from rest_utils import describe_error, fetch_all_rows, rest_get

JST = timezone(timedelta(hours=9), "JST")

# 未指定(手動実行)のとき、この時刻より前の起動は前営業日を T とする。
# update_stocks.py の SNAPSHOT_EXPECTED_BY と同じ値。
SNAPSHOT_EXPECTED_BY = dtime(20, 0)

MIN_STOCK_COVERAGE_RATIO = 0.5  # 期待件数に対する実取得件数の下限比率


def to_jst(now: datetime | None) -> datetime:
    """起動時刻を JST の aware datetime にそろえる(None は実時刻、naive は JST とみなす)。"""
    if now is None:
        return datetime.now(JST)
    if now.tzinfo is None:
        return now.replace(tzinfo=JST)
    return now.astimezone(JST)


def is_market_holiday(d: date) -> bool:
    if d.weekday() >= 5:
        return True
    if jpholiday.is_holiday(d):
        return True
    if (d.month == 12 and d.day == 31) or (d.month == 1 and d.day <= 3):
        return True
    return False


def expected_trading_date(now: datetime) -> date:
    now = to_jst(now)
    d = now.date()
    if now.time() < SNAPSHOT_EXPECTED_BY:
        d -= timedelta(days=1)
    while is_market_holiday(d):
        d -= timedelta(days=1)
    return d


def parse_expected_snapshot_date(value) -> date | None:
    """YYYY-MM-DD を date にする。未指定(None/空)は None。形式が不正なら ValueError。"""
    text = (value or "").strip()
    if not text:
        return None
    if len(text) != 10:
        raise ValueError("形式が YYYY-MM-DD ではありません")
    return date.fromisoformat(text)


def fetch_latest_meta() -> dict | None:
    rows = rest_get("screener_snapshots",
                    {"select": "*", "order": "snapshot_date.desc", "limit": 1})
    return rows[0] if rows else None


def fetch_stocks(snapshot_date: str) -> list[dict]:
    """基準日 S の銘柄別データ(fetch_success=true)を全件取得する。"""
    return fetch_all_rows(
        "screener_stock_snapshots",
        {
            "select": "*",
            "snapshot_date": f"eq.{snapshot_date}",
            "fetch_success": "eq.true",
            "order": "code.asc",
        },
    )


def check_fresh(expected: date) -> tuple[dict | None, list[dict], str | None]:
    """鮮度ガード。戻り値は (スナップショット, 銘柄別データ, 不合格理由)。合格なら理由は None。
    3条件: S>=T / 不完全フラグなし / 銘柄別件数が期待値の50%以上。
    ジョブ内の待機・再試行はしない(起動側の再実行に任せる)。"""
    try:
        snapshot = fetch_latest_meta()
        if snapshot is None:
            return None, [], "スナップショットが存在しない"
        s_str = snapshot.get("snapshot_date")
        try:
            s_date = date.fromisoformat(str(s_str))
        except ValueError:
            return None, [], "スナップショットの日付が不正"
        if s_date < expected:
            return None, [], (f"最新スナップショットが期待取引日分ではない"
                              f"(データ基準日: {s_date.isoformat()} / 期待取引日: {expected.isoformat()})")
        if snapshot.get("is_incomplete"):
            return None, [], "スナップショットが不完全フラグ付き"
        stocks = fetch_stocks(str(s_str))
    except Exception as e:  # 取得失敗も不合格として扱い、例外の種類はログに残す
        return None, [], f"スナップショットの取得に失敗({describe_error(e)})"

    wanted = snapshot.get("success_count") or snapshot.get("total_scanned") or 0
    if wanted and len(stocks) / wanted < MIN_STOCK_COVERAGE_RATIO:
        return None, [], f"銘柄別データの件数が不足({len(stocks)}件 / 期待値{wanted}件)"
    return snapshot, stocks, None


def build_candidates(stocks: list[dict]) -> list[dict]:
    """通知の突合に使う銘柄一覧。スコアが無い銘柄(データ欠損等)は対象外(移植元と同じ)。"""
    candidates = []
    for s in stocks:
        if s.get("jvqm_score") is None:
            continue
        candidates.append({
            "code":              s["code"],
            "name":              s.get("name") or s["code"],
            "price":             s.get("close_price"),
            "current_price":     s.get("close_price"),
            "dead_cross":        bool(s.get("dead_cross")),
            "ma200_breakdown":   bool(s.get("ma200_breakdown")),
            "ichimoku_bearish":  bool(s.get("ichimoku_bearish")),
            "bb_lower_break":    bool(s.get("bb_lower_break")),
            "obv_downtrend":     bool(s.get("obv_downtrend")),
            "volume_surge_down": bool(s.get("volume_surge_down")),
        })
    return candidates
