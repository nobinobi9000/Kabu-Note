"""
通知ペイロードの組み立て(事実の表示のみ)。

題名・本文・tag・data は移植元と同一にする。異なるのは url(Kabu Note の画面)だけ。
文言を変えるときは原則1(助言にあたる表現を使わない)を確認すること。
"""

ICON = "/icon-192.png"
URL_STOCKS = "/stocks"
URL_WATCHLIST = "/watchlist"
URL_DASHBOARD = "/dashboard"

# 売り側条件のキー→事実表示ラベル
SELL_SIGNAL_LABELS = {
    "dead_cross":        "デッドクロス",
    "ma200_breakdown":   "MA200割れ・下向き転換",
    "ichimoku_bearish":  "雲割れ・三役逆転",
    "bb_lower_break":    "BB-2σ割れ",
    "obv_downtrend":     "OBV下降転換",
    "volume_surge_down": "出来高急増を伴う下落",
}


def build_sell_notification(candidate: dict, matched_flags: list[str],
                            user_id: str | None = None,
                            flag_days: dict[str, int] | None = None,
                            trend: tuple[int, int, str] | None = None,
                            flag_capped: set[str] | None = None) -> dict:
    """flag_days: {flag: 連続成立日数}。flag_capped: 履歴の窓の全行で成立していた条件
    (日数が頭打ちなので「N日以上」と表記する)。trend: (今日の成立数, 前日の成立数, ラベル)。"""
    code  = candidate.get("code", "")
    name  = candidate.get("name", code)
    price = candidate.get("current_price") or candidate.get("price")

    def _label(f: str) -> str:
        base = SELL_SIGNAL_LABELS.get(f, f)
        n = (flag_days or {}).get(f)
        if not n:
            return base
        return f"{base}({n}日以上)" if f in (flag_capped or ()) else f"{base}({n}日目)"

    labels = [_label(f) for f in matched_flags]

    body = "・".join(labels)
    if trend:
        today_count, prev_count, label = trend
        body += f" | 前日比:{label}({prev_count}件→{today_count}件)"
    if price:
        body += f" | 現値¥{price:,.0f}"

    return {
        "user_id": user_id,
        "title": f"📉 手仕舞い条件成立: {name}（{code}）",
        "body":  body,
        "tag":   f"kabu-{code}-sell",
        "url":   URL_STOCKS,
        "icon":  ICON,
        "data":  {
            "code":    code,
            "name":    name,
            "price":   price,
            "reasons": labels,
        },
    }


def build_danger_alert_notification(row: dict, user_id: str | None = None) -> dict:
    """保有銘柄の1日の急落。保有目的の設定に関係なく送る。"""
    code  = row.get("code", "")
    name  = row.get("name") or code
    price = row.get("price")
    pct   = row.get("pct_change_1d")
    pct_str = f"{pct:+.1f}%" if pct is not None else "大幅な下落"

    body = f"前営業日比 {pct_str}"
    if price:
        body += f" | 現値¥{price:,.0f}"

    return {
        "user_id": user_id,
        "title": f"🚨 急落を検知: {name}（{code}）",
        "body":  body,
        "tag":   f"kabu-{code}-danger",
        "url":   URL_STOCKS,
        "icon":  ICON,
        "data":  {
            "code":          code,
            "name":          name,
            "price":         price,
            "pct_change_1d": pct,
        },
    }


def build_pnl_alert_notification(code: str, price: float, pnl_rate: float,
                                 threshold_pct: float, direction: str,
                                 user_id: str | None = None) -> dict:
    """direction: "up"(設定した上昇率に到達) / "down"(設定した下落率に到達)。
    損益率とユーザー自身の設定値を示すだけにする。"""
    label = f"設定した上昇率(+{threshold_pct:.1f}%)に到達" if direction == "up" \
        else f"設定した下落率(-{threshold_pct:.1f}%)に到達"
    sign = "+" if pnl_rate >= 0 else ""
    return {
        "user_id": user_id,
        "title": f"📊 損益アラート: {code}",
        "body":  f"{label} | 現在の損益率{sign}{pnl_rate:.1f}% | 現値¥{price:,.0f}",
        "tag":   f"kabu-{code}-pnl",
        "url":   URL_STOCKS,
        "icon":  ICON,
        "data":  {
            "code":          code,
            "price":         price,
            "pnl_rate":      round(pnl_rate, 2),
            "threshold_pct": threshold_pct,
            "direction":     direction,
        },
    }


def build_data_unavailable_notification(code: str, user_id: str | None = None,
                                        held: bool = True) -> dict:
    """監視銘柄のデータ取得に失敗した場合の通知。held はタップ先の画面の選択にだけ使う。"""
    return {
        "user_id": user_id,
        "title": f"📅 データ取得不可: {code}",
        "body":  "本日はこの銘柄のデータを取得できませんでした。",
        "tag":   f"kabu-{code}-unavailable",
        "url":   URL_STOCKS if held else URL_WATCHLIST,
        "icon":  ICON,
        "data":  {"code": code, "unavailable": True},
    }


def build_no_delivery_notification(reason: str) -> dict:
    """「本日配信なし」。宛先(broadcast か user_id か)は呼び出し側が付ける。"""
    return {
        "title": "📅 本日のシグナル配信について",
        "body":  f"本日はスクリーニングデータが準備できなかったため配信を見送りました（{reason}）。",
        "tag":   "kabu-signal-no-delivery",
        "url":   URL_DASHBOARD,
        "icon":  ICON,
        "data":  {"no_delivery": True, "reason": reason},
    }
