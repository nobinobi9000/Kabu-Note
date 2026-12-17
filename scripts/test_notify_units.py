"""
通知バッチの部品テスト(カレンダー・ページング・履歴と連続日数・文言・HTTP の形)と、
ソース・workflow の静的検査。
"""

import contextlib
import io
import json
import re
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_notify_support as ts  # noqa: E402
from test_notify_support import C1, C2, C5, S, U1, Harness, jst  # noqa: E402

import ledger  # noqa: E402
import main as notify_main  # noqa: E402
import matcher  # noqa: E402
import messages  # noqa: E402
import snapshot  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
NOTIFY = ROOT / "scripts" / "notify"
WORKFLOW = ROOT / ".github" / "workflows" / "daily_notify.yml"


class TestCalendar(unittest.TestCase):
    CASES = [
        (jst(2026, 10, 9, 19, 59), date(2026, 10, 8)),
        (jst(2026, 10, 9, 20, 0), date(2026, 10, 9)),
        (jst(2026, 10, 10, 0, 30), date(2026, 10, 9)),
        (jst(2026, 10, 12, 23, 0), date(2026, 10, 9)),    # 平日祝日
        (jst(2026, 10, 13, 20, 0), date(2026, 10, 13)),
        (jst(2026, 12, 31, 21, 0), date(2026, 12, 30)),
        (jst(2027, 1, 4, 19, 0), date(2026, 12, 30)),
        (jst(2027, 1, 4, 20, 0), date(2027, 1, 4)),
    ]

    def test_table(self):
        for now, expected in self.CASES:
            with self.subTest(now=now.isoformat()):
                self.assertEqual(snapshot.expected_trading_date(now), expected)

    def test_utc_input(self):
        self.assertEqual(snapshot.expected_trading_date(datetime(2026, 10, 9, 11, 0, tzinfo=timezone.utc)),
                         date(2026, 10, 9))

    def test_same_as_daily_stock_update(self):
        import update_stocks
        self.assertEqual(snapshot.SNAPSHOT_EXPECTED_BY, update_stocks.SNAPSHOT_EXPECTED_BY)
        day = date(2026, 1, 1).toordinal()
        for i in range(800):
            d = date.fromordinal(day + i)
            self.assertEqual(snapshot.is_market_holiday(d), update_stocks.is_tse_holiday(d), d)

    def test_quiet_hours_boundaries(self):
        for (hh, mm), quiet in (((22, 59), False), ((23, 0), True), ((0, 0), True),
                                ((6, 59), True), ((7, 0), False)):
            self.assertEqual(notify_main.is_quiet_hours(jst(2026, 10, 9, hh, mm)), quiet)
        self.assertTrue(notify_main.is_quiet_hours(datetime(2026, 10, 9, 15, 0, tzinfo=timezone.utc)))


def _holdings(n):
    return [{"id": i + 1, "user_id": f"user-{i % 50:03d}", "code": f"{1000 + i}",
             "is_long_term": bool(i % 2), "cost_price": 100 + i,
             "take_profit_pct": None, "stop_loss_pct": None} for i in range(n)]


class TestSupabaseHeaders(unittest.TestCase):
    def test_new_and_legacy_keys(self):
        import os
        from unittest import mock

        import rest_utils

        cases = {
            "sb_secret_fake": {"apikey": "sb_secret_fake"},
            "fake-legacy-key": {"apikey": "fake-legacy-key",
                                "Authorization": "Bearer fake-legacy-key"},
        }
        for key, expected in cases.items():
            with mock.patch.dict(os.environ, {"SUPABASE_SERVICE_ROLE_KEY": key}):
                self.assertEqual(rest_utils.supabase_headers(), expected)


class TestPaging(unittest.TestCase):
    def test_all_rows_across_pages(self):
        for n, ranges in ((2300, ["0-999", "1000-1999", "2000-2999"]),
                          (1000, ["0-999", "1000-1999"]), (0, ["0-999"])):
            with self.subTest(n=n), Harness({"holdings": _holdings(n), "watchlist": []}) as h:
                user_map = matcher.fetch_user_code_map()
                self.assertEqual(sum(len(v["holdings"]) for v in user_map.values()), n)
                reqs = h.server.calls_to("holdings")
                self.assertEqual([r["headers"]["range"] for r in reqs], ranges)
                for r in reqs:
                    self.assertIn(("order", "id.asc"), r["params"])

    def test_settings_and_snapshot_are_paged(self):
        tables = ts.make_tables()
        tables["pnl_alert_settings"] = [
            {"user_id": f"u{i:05d}", "take_profit_pct": 1, "stop_loss_pct": 1} for i in range(1500)]
        tables["screener_stock_snapshots"] = [ts.stock_row(S, f"{2000 + i}", "x") for i in range(2300)]
        with Harness(tables):
            self.assertEqual(len(matcher.fetch_pnl_alert_thresholds()), 1500)
            self.assertEqual(len(snapshot.fetch_stocks(S)), 2300)


class TestSellHistory(unittest.TestCase):
    def test_window_is_anchored_on_snapshot_date(self):
        with Harness() as h:
            hist = matcher.fetch_sell_flag_history({C2, C5}, S)
            req = h.server.calls_to("screener_stock_snapshots")[0]
            self.assertIn(("snapshot_date", "gte.2026-09-19"), req["params"])
            self.assertIn(("snapshot_date", f"lte.{S}"), req["params"])
            self.assertEqual([r["snapshot_date"] for r in hist[C2]],
                             ["2026-10-09", "2026-10-08", "2026-10-07", "2026-10-06"])
            self.assertEqual(len(hist[C5]), 5)

    def test_no_trend_when_head_row_is_not_snapshot_date(self):
        rows = [ts.stock_row(d, C2, "B", dead_cross=True) for d in ("2026-10-08", "2026-10-07")]
        res = matcher.compute_sell_flag_trend(rows, ["dead_cross"], S)
        self.assertIsNone(res["trend"])
        self.assertEqual((res["days"], res["capped"]), ({"dead_cross": 1}, set()))

    def test_capped_streak_and_trend_labels(self):
        rows = [ts.stock_row(d, C2, "B", dead_cross=True, obv_downtrend=(d >= "2026-10-08"))
                for d in ("2026-10-09", "2026-10-08", "2026-10-07")]
        res = matcher.compute_sell_flag_trend(rows, ["dead_cross", "obv_downtrend"], S)
        self.assertEqual(res["days"], {"dead_cross": 3, "obv_downtrend": 2})
        self.assertEqual(res["capped"], {"dead_cross"})
        self.assertEqual(res["trend"], (2, 2, "変化なし"))
        body = messages.build_sell_notification(
            {"code": C2, "name": "架空B", "current_price": 2000}, ["dead_cross", "obv_downtrend"],
            flag_days=res["days"], trend=res["trend"], flag_capped=res["capped"])["body"]
        self.assertEqual(body, "デッドクロス(3日以上)・OBV下降転換(2日目) | 前日比:変化なし(2件→2件) | 現値¥2,000")
        for today, prev, label in ((2, 1, "悪化"), (1, 2, "改善")):
            pair = [ts.stock_row(S, C2, "B", dead_cross=True, obv_downtrend=today == 2),
                    ts.stock_row("2026-10-08", C2, "B", dead_cross=True, obv_downtrend=prev == 2)]
            self.assertEqual(matcher.compute_sell_flag_trend(pair, ["dead_cross"], S)["trend"],
                             (today, prev, label))


class TestPnl(unittest.TestCase):
    def build(self, price, cost=100.0, up=None, down=None, default=None, long_term=False):
        cost_map = {U1: {C1: {"cost_price": cost, "take_profit_pct": up, "stop_loss_pct": down,
                              "is_long_term": long_term}}}
        thresholds = {U1: default} if default else {}
        return matcher.build_pnl_alert_notifications(cost_map, thresholds, {C1: price})

    def test_boundaries_and_priority(self):
        both = {"take_profit_pct": 20.0, "stop_loss_pct": 10.0}
        self.assertEqual(len(self.build(120.0, default=both)), 1)
        self.assertEqual(len(self.build(119.9, default=both)), 0)
        self.assertEqual(len(self.build(90.0, default=both)), 1)
        self.assertEqual(len(self.build(90.1, default=both)), 0)
        self.assertEqual(len(self.build(115.0, up=10.0, default=both)), 1)
        self.assertEqual(len(self.build(125.0, up=30.0, default=both)), 0)
        self.assertEqual(len(self.build(200.0)), 0)                      # 設定なし
        self.assertEqual(len(self.build(200.0, default=both, long_term=True)), 0)
        self.assertEqual(len(self.build(None, default=both)), 0)
        self.assertEqual(len(self.build(200.0, cost=0.0, default=both)), 0)

    def test_wording(self):
        (n,) = self.build(90.0, down=10.0)
        self.assertEqual(n["title"], f"📊 損益アラート: {C1}")
        self.assertEqual(n["body"], "設定した下落率(-10.0%)に到達 | 現在の損益率-10.0% | 現値¥90")


class TestWording(unittest.TestCase):
    def test_titles(self):
        crash = messages.build_danger_alert_notification(
            {"code": C1, "name": "架空A", "price": 500, "pct_change_1d": -8.2})
        self.assertEqual((crash["title"], crash["body"]),
                         (f"🚨 急落を検知: 架空A（{C1}）", "前営業日比 -8.2% | 現値¥500"))
        unknown = messages.build_danger_alert_notification({"code": C1})
        self.assertEqual(unknown["body"], "前営業日比 大幅な下落")
        un = messages.build_data_unavailable_notification(C1, held=False)
        self.assertEqual((un["title"], un["body"], un["url"]),
                         (f"📅 データ取得不可: {C1}", "本日はこの銘柄のデータを取得できませんでした。", "/watchlist"))


class TestLedgerRequests(unittest.TestCase):
    def test_get_and_upsert_shape(self):
        with Harness() as h:
            self.assertIsNone(ledger.get(S, "delivery"))
            get = h.server.calls_to("kabu_note_deliveries")[0]
            self.assertEqual(get["method"], "GET")
            for param in (("target_date", f"eq.{S}"), ("kind", "eq.delivery"), ("limit", "1")):
                self.assertIn(param, get["params"])
            self.assertTrue(ledger.record(S, "delivery", "sent", 9, "all", "run-1",
                                          jst(2026, 10, 10, 0, 47)))
            post = h.server.calls_to("kabu_note_deliveries")[1]
            self.assertEqual(post["params"], [("on_conflict", "target_date,kind")])
            self.assertIn("resolution=merge-duplicates", post["headers"]["prefer"])
            body = json.loads(post["body"])
            self.assertEqual(set(body), {"target_date", "kind", "route", "notification_count",
                                         "scope", "run_id", "delivered_at", "resend_count"})
            self.assertEqual(body["delivered_at"], "2026-10-09T15:47:00+00:00")

    def test_covers(self):
        self.assertFalse(ledger.covers(None, "all"))
        self.assertTrue(ledger.covers({"scope": "all"}, "all"))
        self.assertTrue(ledger.covers({"scope": "all"}, "allowlist"))
        self.assertTrue(ledger.covers({"scope": "allowlist"}, "allowlist"))
        self.assertFalse(ledger.covers({"scope": "allowlist"}, "all"))

    def test_errors_do_not_include_url(self):
        with Harness() as h, contextlib.redirect_stdout(io.StringIO()) as out:
            h.server.fail[("GET", "kabu_note_deliveries")] = 500
            h.server.fail[("POST", "kabu_note_deliveries")] = 500
            with self.assertRaises(ledger.LedgerUnavailable) as cm:
                ledger.get(S, "delivery")
            self.assertNotIn("fake-supabase", str(cm.exception))
            self.assertFalse(ledger.record(S, "delivery", "sent", 1, "all", None, jst(2026, 10, 9, 19, 0)))
            self.assertNotIn("fake-supabase", out.getvalue())


class TestStaticChecks(unittest.TestCase):
    # 原則1の禁止語。このファイル自体が検索に掛からないように文字コードから組み立てる
    BANNED = tuple("".join(chr(int(code, 16)) for code in word.split()) for word in (
        "63a8 5968", "304a 3059 3059 3081", "30a8 30f3 30c8 30ea 30fc 306b",
        "8cb7 3044 6642", "58f2 308a 6642", "72d9 3044 76ee",
        "3059 3079 304d", "52dd 7387", "5229 78ba", "640d 5207"))

    def sources(self):
        return sorted(NOTIFY.glob("*.py")) + [WORKFLOW]

    def test_single_pipeline(self):
        """B3 外部の取得元を持ち込まない。通信先は Supabase・自前の送信 API・Resend だけ"""
        self.assertGreaterEqual(len(self.sources()), 10)
        for p in self.sources():
            text = p.read_text(encoding="utf-8")
            for needle in ("yfinance", "yf.", "kabutan", "tdnet", "dotenv"):
                self.assertNotIn(needle, text.lower(), f"{p.name}: {needle}")
            for url in re.findall(r"https?://[^\s\"'}]+", text):
                self.assertTrue(url.startswith("https://api.resend.com/"), f"{p.name}: {url}")

    def test_no_banned_words(self):
        for p in self.sources():
            text = p.read_text(encoding="utf-8")
            for word in self.BANNED:
                self.assertNotIn(word, text, p.name)

    def test_no_wall_clock_outside_to_jst(self):
        pat = re.compile(r"date\.today\(\)|datetime\.now\(|utcnow\(|time\.time\(|time\.sleep\(")
        hits = [(p.name, m.group()) for p in NOTIFY.glob("*.py")
                for m in pat.finditer(p.read_text(encoding="utf-8"))]
        # time.sleep は読み取りの再試行の待ちだけ(時計は読まない)
        self.assertEqual(sorted(hits), [("rest_utils.py", "time.sleep("), ("snapshot.py", "datetime.now(")])

    def test_notify_requirements_are_pinned(self):
        lines = [l.strip() for l in (ROOT / "requirements-notify.txt").read_text(encoding="utf-8").splitlines()
                 if l.strip() and not l.startswith("#")]
        for line in lines:
            self.assertRegex(line, r"^[a-z0-9-]+==[0-9.]+$")
        names = {l.split("==")[0] for l in lines}
        self.assertTrue({"requests", "jpholiday"} <= names)
        self.assertFalse(names & {"yfinance", "supabase"})
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"pip install.*", text), ["pip install -r requirements-notify.txt"])

    def test_workflow(self):
        raw = WORKFLOW.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        text = raw.decode("utf-8")
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotIn("schedule", code)
        self.assertNotIn("cron:", code)
        self.assertNotIn("echo", code)
        self.assertIn("run-name: Kabu Note - Daily Notify (dry_run=${{ inputs.dry_run }})", text)
        self.assertIn("group: kabu-note-daily-notify", text)
        self.assertIn("cancel-in-progress: false", text)
        self.assertRegex(code, r"dry_run:\s*\n\s*description:.*\n\s*type: boolean\s*\n\s*default: true")
        self.assertRegex(code, r"force_resend:\s*\n\s*description:.*\n\s*type: boolean\s*\n\s*default: false")
        for name in ("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "PUSH_SEND_API_URL", "CRON_SECRET",
                     "NOTIFY_ALLOWLIST", "RESEND_API_KEY", "RESEND_FROM_EMAIL"):
            self.assertRegex(code, name + r":\s+\$\{\{ secrets\." + name + r" \}\}")


if __name__ == "__main__":
    unittest.main()
