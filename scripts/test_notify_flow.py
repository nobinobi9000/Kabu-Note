"""
通知バッチ全体の流れ(台帳・DRY・起動時刻・受信者・静音・鮮度ガード・ログ)のテスト。
本番の Supabase・送信 API・Resend には接続しない(test_notify_support の偽サーバー)。

移植元のテストのうち、買い側・適時開示・静音キュー(flush)・latest.json のケースは、
その機能を移していないので対象外。待機を伴う再試行(15分×3回)も移していない。

実行(リポジトリのルートで):
  python -B -m unittest scripts.test_notify_flow scripts.test_notify_units
"""

import os
import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_notify_support as ts  # noqa: E402
from test_notify_support import (  # noqa: E402
    C4, EXPECTED_PERSONAL, S, U1, U2, Harness, contents, jst, pairs)

# 静音時間帯でない起動時刻(当日夜・土曜・日曜・平日祝日・遅延起動・年末年始)
DAY_TIMES = [
    jst(2026, 10, 9, 16, 50), jst(2026, 10, 9, 19, 59), jst(2026, 10, 10, 12, 0),
    jst(2026, 10, 11, 15, 0), jst(2026, 10, 12, 18, 5), jst(2026, 10, 13, 7, 0),
    jst(2026, 12, 31, 12, 0), jst(2027, 1, 2, 12, 0),
]
QUIET_TIMES = [jst(2026, 10, 9, 23, 0), jst(2026, 10, 10, 0, 30), jst(2026, 10, 10, 6, 59)]


class Base(unittest.TestCase):
    def finish(self, h):
        self.assertEqual(h.server.unexpected, [], "偽サーバーに未登録のURLへのリクエストがあった")

    def ledger(self, h):
        return [(r["target_date"], r["kind"], r["route"], r["notification_count"], r["scope"],
                 r["resend_count"]) for r in h.server.rows("kabu_note_deliveries")]


class TestStartTime(Base):
    """B5 起動時刻に依存しない"""

    def test_same_notifications_and_ledger_for_any_start_time(self):
        baseline = None
        for now in DAY_TIMES:
            with self.subTest(now=now.isoformat()), Harness() as h:
                rc, out = h.run(now, expected_snapshot_date=S)
                self.assertEqual(rc, 0, out)
                current = contents(h.server.sent())
                baseline = baseline or current
                self.assertEqual(current, baseline)
                self.assertEqual(pairs(h.server.sent()), EXPECTED_PERSONAL)
                self.assertEqual(len(h.server.sent()), 6)
                self.assertEqual(self.ledger(h), [(S, "delivery", "sent", 6, "all", 0)])
                self.finish(h)

    def test_dry_run_output_is_identical_including_quiet_and_holidays(self):
        outputs = set()
        for now in DAY_TIMES + QUIET_TIMES:
            with self.subTest(now=now.isoformat()), Harness() as h:
                rc, out = h.run(now, dry_run=True, expected_snapshot_date=S)
                self.assertEqual(rc, 0, out)
                # 起動時刻そのものの表示と、静音時間帯の予定経路の行だけは時刻で変わる
                outputs.add("\n".join(
                    line for line in out.splitlines()
                    if not line.startswith(("--- 通知バッチ開始", "[診断] データ基準日=",
                                            "[DRY_RUN] 予定経路="))))
                self.finish(h)
        self.assertEqual(len(outputs), 1)

    def test_default_expected_date_without_input(self):
        # 20:00 より前は前営業日が T なので S=10/9 は合格し、20:00 以降の次の営業日は不合格
        for now, expected_rc in ((jst(2026, 10, 9, 20, 0), 0), (jst(2026, 10, 10, 12, 0), 0),
                                 (jst(2026, 10, 13, 19, 59), 0), (jst(2026, 10, 13, 20, 0), 1)):
            with self.subTest(now=now.isoformat()), Harness() as h:
                rc, out = h.run(now)
                self.assertEqual(rc, expected_rc, out)
                self.finish(h)

    def test_snapshot_older_than_expected_is_rejected(self):
        for now in (jst(2026, 10, 13, 16, 50), jst(2026, 10, 14, 12, 0)):
            with self.subTest(now=now.isoformat()), Harness() as h:
                rc, out = h.run(now, expected_snapshot_date="2026-10-13")
                self.assertEqual(rc, 1, out)
                self.assertEqual([n["tag"] for n in h.server.sent()], ["kabu-signal-no-delivery"])
                self.assertEqual(self.ledger(h), [("2026-10-13", "no_delivery", "sent", 1, "all", 0)])
                self.finish(h)

    def test_invalid_expected_date_does_nothing(self):
        with Harness() as h:
            rc, out = h.run(jst(2026, 10, 9, 18, 0), expected_snapshot_date="2026/10/09")
            self.assertEqual(rc, 1, out)
            self.assertEqual(h.server.log, [])


class TestDryRun(Base):
    """B4 DRY は書き込み 0 回"""

    def test_only_get_requests_in_every_path(self):
        def incomplete(t):
            t["screener_snapshots"][-1]["is_incomplete"] = True

        def nothing(t):
            pass

        for label, mutate, expected_rc in (("配信", nothing, 0), ("配信なし", incomplete, 1)):
            for allowlist in ("*", U1, None):
                with self.subTest(path=label, allowlist=allowlist):
                    tables = ts.make_tables()
                    mutate(tables)
                    with Harness(tables, allowlist=allowlist) as h:
                        rc, out = h.run(jst(2026, 10, 9, 19, 0), dry_run=True)
                        self.assertEqual(rc, expected_rc, out)
                        self.assertGreater(len(h.server.log), 0)
                        self.assertEqual({r["method"] for r in h.server.log}, {"GET"})
                        self.assertEqual(h.server.push_calls, [])
                        self.assertEqual(h.server.email_calls, [])
                        self.finish(h)

    def test_output_shows_counts_before_and_after_and_route(self):
        with Harness(allowlist=U2) as h:
            _, out = h.run(jst(2026, 10, 9, 19, 0), dry_run=True)
            self.assertIn("適用前: 合計6件（手仕舞い2 / 損益1 / 急落2 / 取得不可1）ユーザー数2", out)
            self.assertIn("適用後: 合計1件（手仕舞い0 / 損益0 / 急落1 / 取得不可0）ユーザー数1", out)
            self.assertIn("予定経路=sent", out)

    def test_dry_run_env_defaults_to_dry(self):
        for value, writes in ((None, False), ("", False), ("true", False), ("yes?", False),
                              ("false", True), ("False", True)):
            env = {} if value is None else {"DRY_RUN": value}
            with self.subTest(DRY_RUN=value), Harness(env=env) as h:
                h.run(jst(2026, 10, 9, 19, 0), dry_run=None)
                self.assertEqual(bool(h.server.non_get_since()), writes)


class TestLedger(Base):
    """B6 台帳"""

    def test_delivered_snapshot_is_not_resent(self):
        with Harness() as h:
            self.assertEqual(h.run(jst(2026, 10, 9, 18, 0))[0], 0)
            mark = h.server.mark()
            # T が次の営業日に進む前の起動は、どの時刻でも何も書かない(T 超過は別のテスト)
            for now in DAY_TIMES + QUIET_TIMES:
                if now >= jst(2026, 10, 13, 20, 0):
                    continue
                rc, out = h.run(now)
                self.assertEqual(rc, 0, out)
                self.assertIn("[配信済み]", out)
            self.assertEqual(len(h.server.push_calls), 1)
            self.assertEqual(h.server.non_get_since(mark), [])
            self.finish(h)

    def test_holiday_rerun_writes_nothing(self):
        with Harness() as h:
            h.run(jst(2026, 10, 9, 18, 0))
            mark = h.server.mark()
            rc, out = h.run(jst(2026, 10, 12, 18, 5))
            self.assertEqual(rc, 0, out)
            self.assertEqual(h.server.non_get_since(mark), [])

    def test_force_resend_counts(self):
        with Harness() as h:
            h.run(jst(2026, 10, 9, 18, 0))
            for expected in (1, 2):
                rc, out = h.run(jst(2026, 10, 9, 19, 0), force_resend=True)
                self.assertEqual(rc, 0, out)
                self.assertEqual(self.ledger(h), [(S, "delivery", "sent", 6, "all", expected)])
            self.assertEqual(len(h.server.push_calls), 3)

    def test_force_resend_env_values(self):
        for value, resend in (("", False), ("false", False), ("true", True)):
            with self.subTest(FORCE_RESEND=value), Harness(env={"FORCE_RESEND": value}) as h:
                h.run(jst(2026, 10, 9, 18, 0))
                h.run(jst(2026, 10, 9, 19, 0))
                self.assertEqual(len(h.server.push_calls), 2 if resend else 1)

    def test_allowlist_record_is_resent_to_everyone_but_not_vice_versa(self):
        with Harness(allowlist=U1) as h:
            h.run(jst(2026, 10, 9, 18, 0))
            self.assertEqual(self.ledger(h), [(S, "delivery", "sent", 5, "allowlist", 0)])
            h.run(jst(2026, 10, 9, 18, 5))
            self.assertEqual(len(h.server.push_calls), 1)
            os.environ["NOTIFY_ALLOWLIST"] = "*"
            rc, out = h.run(jst(2026, 10, 9, 18, 10))
            self.assertEqual(rc, 0, out)
            self.assertEqual(len(h.server.push_calls), 2)
            self.assertEqual(self.ledger(h), [(S, "delivery", "sent", 6, "all", 0)])
            os.environ["NOTIFY_ALLOWLIST"] = U1
            h.run(jst(2026, 10, 9, 18, 15))
            self.assertEqual(len(h.server.push_calls), 2)
            self.finish(h)

    def test_zero_notifications_are_recorded_as_none(self):
        # U2 の通知は C4 の急落だけなので、急落が無ければ 0 件
        tables = ts.make_tables()
        for row in tables["screener_stock_snapshots"]:
            row["crash_alert_1d"] = False
        with Harness(tables, allowlist=U2) as h:
            rc, out = h.run(jst(2026, 10, 9, 18, 0))
            self.assertEqual(rc, 0, out)
            self.assertEqual(h.server.push_calls, [])
            self.assertEqual(self.ledger(h), [(S, "delivery", "none", 0, "allowlist", 0)])

    def test_read_failure_still_delivers(self):
        with Harness() as h:
            h.server.fail[("GET", "kabu_note_deliveries")] = 500
            rc, out = h.run(jst(2026, 10, 9, 18, 0))
            self.assertEqual(rc, 1, out)
            self.assertIn("【警告】配信台帳を確認できませんでした", out)
            self.assertEqual(len(h.server.sent()), 6)

    def test_missing_table_still_delivers_and_warns(self):
        tables = ts.make_tables()
        del tables["kabu_note_deliveries"]
        with Harness(tables) as h:
            rc, out = h.run(jst(2026, 10, 9, 18, 0))
            self.assertEqual(rc, 1, out)
            self.assertEqual(len(h.server.sent()), 6)
            self.assertIn("二重配信になります", out)

    def test_write_failure(self):
        with Harness() as h:
            h.server.fail[("POST", "kabu_note_deliveries")] = 500
            rc, out = h.run(jst(2026, 10, 9, 18, 0))
            self.assertEqual(rc, 1, out)
            self.assertIn("二重配信になります", out)
            self.assertEqual(len(h.server.sent()), 6)

    def test_send_failure_is_not_recorded_and_can_be_retried(self):
        with Harness() as h:
            for response in ((500, {"error": "x"}), (401, {"error": "Unauthorized"}),
                             (200, {"ok": False, "sent": 0, "failed": 1}), (302, {"ok": True})):
                h.server.push_response = response
                rc, out = h.run(jst(2026, 10, 9, 18, 0))
                self.assertEqual(rc, 1, out)
                self.assertEqual(self.ledger(h), [])
            h.server.push_response = (200, None)
            self.assertEqual(h.run(jst(2026, 10, 9, 18, 30))[0], 0)
            self.assertEqual(len(self.ledger(h)), 1)

    def test_no_delivery_is_notified_once_per_expected_date(self):
        with Harness() as h:
            for _ in range(4):
                rc, out = h.run(jst(2026, 10, 13, 17, 0), expected_snapshot_date="2026-10-13")
                self.assertEqual(rc, 1, out)
            self.assertEqual(len(h.server.push_calls), 1)
            self.assertEqual(len(h.server.email_calls), 2)   # 有料会員2人に1回ずつ
            self.assertIn("[通知済み]", out)
            # 別の T は改めて通知する
            h.run(jst(2026, 10, 14, 17, 0), expected_snapshot_date="2026-10-14")
            self.assertEqual(len(h.server.push_calls), 2)
            # force_resend は再送して回数が増える
            h.run(jst(2026, 10, 14, 17, 5), expected_snapshot_date="2026-10-14", force_resend=True)
            self.assertEqual(len(h.server.push_calls), 3)
            self.assertEqual([r["resend_count"] for r in h.server.rows("kabu_note_deliveries")], [0, 1])
            self.finish(h)

    def test_snapshot_arriving_later_is_delivered(self):
        with Harness() as h:
            h.run(jst(2026, 10, 13, 17, 0), expected_snapshot_date="2026-10-13")
            later = ts.make_tables("2026-10-13")
            for table in ("screener_snapshots", "screener_stock_snapshots"):
                h.server.tables[table].extend(
                    r for r in later[table] if r["snapshot_date"] == "2026-10-13")
            rc, out = h.run(jst(2026, 10, 13, 17, 30), expected_snapshot_date="2026-10-13")
            self.assertEqual(rc, 0, out)
            self.assertEqual([(r["target_date"], r["kind"]) for r in h.server.rows("kabu_note_deliveries")],
                             [("2026-10-13", "no_delivery"), ("2026-10-13", "delivery")])


class TestScopeNeverDowngrades(Base):
    """cycle-2: 全員に配信した記録は、後の許可リスト実行で下がらない"""

    def run_as(self, h, allowlist, **kwargs):
        os.environ["NOTIFY_ALLOWLIST"] = allowlist
        kwargs.setdefault("now", jst(2026, 10, 9, 18, 0))
        return h.run(kwargs.pop("now"), **kwargs)

    def test_delivery_stays_all_after_forced_allowlist_run(self):
        with Harness() as h:
            self.run_as(h, "*")
            self.assertEqual(self.run_as(h, U1, force_resend=True)[0], 0)
            self.assertEqual(self.ledger(h), [(S, "delivery", "sent", 5, "all", 1)])
            rc, out = self.run_as(h, "*")
            self.assertEqual(rc, 0, out)
            self.assertEqual(len(h.server.push_calls), 2)   # 3回目は送らない
            self.finish(h)

    def test_no_delivery_stays_all_after_forced_allowlist_run(self):
        kw = dict(now=jst(2026, 10, 13, 17, 0), expected_snapshot_date="2026-10-13")
        with Harness() as h:
            self.run_as(h, "*", **kw)
            self.run_as(h, U1, force_resend=True, **kw)
            self.assertEqual(self.ledger(h)[0][4], "all")
            self.run_as(h, "*", **kw)
            self.assertEqual(len(h.server.push_calls), 2)

    def test_unreadable_ledger_does_not_overwrite_all(self):
        with Harness() as h:
            self.run_as(h, "*")
            h.server.fail[("GET", "kabu_note_deliveries")] = 500
            rc, out = self.run_as(h, U1)
            self.assertEqual(rc, 1, out)
            self.assertEqual(self.ledger(h), [(S, "delivery", "sent", 6, "all", 0)])


class TestNoDeliveryAfterDelivery(Base):
    """cycle-2: 配信済みの T に「本日配信なし」を送らない"""

    def test_read_failure_after_delivery(self):
        for first, second, force in (("*", "*", False), ("*", "*", True), (U1, "*", False)):
            for table in ("screener_snapshots", "screener_stock_snapshots"):
                with self.subTest(first=first, force=force, table=table), Harness(allowlist=first) as h:
                    h.run(jst(2026, 10, 9, 18, 0))
                    before = self.ledger(h)
                    os.environ["NOTIFY_ALLOWLIST"] = second
                    h.server.fail[("GET", table)] = 500
                    if table == "screener_stock_snapshots" and not force and first == second:
                        expected_rc = 0      # 配信済みの判定で先に終了する
                    else:
                        expected_rc = 1
                    rc, out = h.run(jst(2026, 10, 9, 20, 30), expected_snapshot_date=S,
                                    force_resend=force)
                    self.assertEqual(rc, expected_rc, out)
                    self.assertEqual(len(h.server.push_calls), 1)
                    self.assertEqual(h.server.email_calls, [])
                    self.assertEqual(self.ledger(h), before)


class TestPartialFailure(Base):
    """cycle-2: 1件でも送れていれば記録して非ゼロ終了し、全員に再送しない"""
    PARTIAL = (200, {"ok": False, "sent": 1, "failed": 1})
    NOTHING = (200, {"ok": False, "sent": 0, "failed": 2})

    def test_delivery(self):
        with Harness() as h:
            h.server.push_response = self.PARTIAL
            rc, out = h.run(jst(2026, 10, 9, 18, 0))
            self.assertEqual(rc, 1, out)
            self.assertEqual(self.ledger(h), [(S, "delivery", "sent", 6, "all", 0)])
            for _ in range(3):
                self.assertEqual(h.run(jst(2026, 10, 9, 18, 30))[0], 0)
            self.assertEqual(len(h.server.push_calls), 1)

    def test_no_delivery_and_mail_once(self):
        kw = dict(expected_snapshot_date="2026-10-13")
        with Harness() as h:
            h.server.push_response = self.PARTIAL
            for _ in range(4):
                self.assertEqual(h.run(jst(2026, 10, 13, 17, 0), **kw)[0], 1)
            self.assertEqual((len(h.server.push_calls), len(h.server.email_calls)), (1, 2))
            self.assertEqual(self.ledger(h), [("2026-10-13", "no_delivery", "sent", 1, "all", 0)])

    def test_mail_is_not_repeated_while_push_is_retried(self):
        kw = dict(expected_snapshot_date="2026-10-13")
        with Harness() as h:
            h.server.push_response = self.NOTHING
            for _ in range(3):
                self.assertEqual(h.run(jst(2026, 10, 13, 17, 0), **kw)[0], 1)
            self.assertEqual((len(h.server.push_calls), len(h.server.email_calls)), (3, 2))
            self.assertEqual(self.ledger(h), [("2026-10-13", "no_delivery", "none", 0, "all", 0)])
            h.server.push_response = (200, None)
            h.run(jst(2026, 10, 13, 17, 30), **kw)
            h.run(jst(2026, 10, 13, 17, 40), **kw)
            self.assertEqual((len(h.server.push_calls), len(h.server.email_calls)), (4, 2))
            self.assertEqual(self.ledger(h), [("2026-10-13", "no_delivery", "sent", 1, "all", 0)])
            self.finish(h)


class TestReadRetry(Base):
    """cycle-2: 読み取りの短い再試行"""
    TABLES = ("screener_snapshots", "screener_stock_snapshots", "watchlist", "holdings",
              "pnl_alert_settings", "kabu_note_deliveries")

    def test_transient_failures_are_recovered(self):
        errors = (500, 503, 429, ts.requests.ConnectionError("x"), ts.requests.Timeout("x"))
        for table in self.TABLES:
            for error in errors:
                with self.subTest(table=table, error=error), Harness() as h:
                    h.server.flaky[("GET", table)] = [2, error]
                    rc, out = h.run(jst(2026, 10, 9, 19, 0))
                    self.assertEqual(rc, 0, out)
                    self.assertEqual(pairs(h.server.sent()), EXPECTED_PERSONAL)
                    self.assertIn("再試行します", out)

    def test_three_attempts_and_no_retry_on_4xx(self):
        for status, attempts in ((500, 3), (404, 1)):
            with self.subTest(status=status), Harness() as h:
                h.server.fail[("GET", "watchlist")] = status
                self.assertEqual(h.run(jst(2026, 10, 9, 19, 0))[0], 1)
                self.assertEqual(len(h.server.calls_to("watchlist")), attempts)


class TestAllowlistMistakes(Base):
    """cycle-2: 許可リストの誤記は送信も記録もしない"""

    def test_invalid_values(self):
        for value in (f"{U1}\uff0c{U2}", '"*"', "**", "\uff0a", f'"{U1}"', f"{U1};{U2}", f"{U1} {U2}",
                      "user@example.test", U1[:-1], f"*,{U1}", f"{U1},typo", "\ufeff*"):
            for dry_run in (True, False):
                for expected in (S, "2026-10-13"):
                    with self.subTest(value=value, dry_run=dry_run, expected=expected):
                        with Harness(allowlist=value) as h:
                            rc, out = h.run(jst(2026, 10, 9, 19, 0), dry_run=dry_run,
                                            expected_snapshot_date=expected)
                            self.assertEqual(rc, 1, out)
                            self.assertIn("形式が不正", out)
                            self.assertEqual(h.server.log, [])
                            for needle in (U1[:8], U2[:8], "typo", "example.test"):
                                self.assertNotIn(needle, out)

    def test_no_matching_user(self):
        unknown = "99999999-0000-0000-0000-000000000000"
        for dry_run in (True, False):
            for expected in (S, "2026-10-13"):
                with self.subTest(dry_run=dry_run, expected=expected), Harness(allowlist=unknown) as h:
                    rc, out = h.run(jst(2026, 10, 9, 19, 0), dry_run=dry_run,
                                    expected_snapshot_date=expected)
                    self.assertEqual(rc, 1, out)
                    self.assertIn("一致する利用者が0人", out)
                    self.assertEqual((h.server.non_get_since(), h.server.email_calls), ([], []))
                    self.assertNotIn(unknown[:8], out)

    def test_partly_unknown_and_uppercase(self):
        unknown = "99999999-0000-0000-0000-000000000000"
        with Harness(allowlist=f"{U1.upper()},{unknown},") as h:
            rc, out = h.run(jst(2026, 10, 9, 19, 0))
            self.assertEqual(rc, 0, out)
            self.assertEqual({n["user_id"] for n in h.server.sent()}, {U1})
            self.assertIn("1 人は保有・ウォッチリストのデータがありません", out)

    def test_unverifiable_and_nothing_sent_is_not_recorded(self):
        with Harness(allowlist=U1, resend=False) as h:
            h.server.fail[("GET", "watchlist")] = 500
            h.server.push_response = (200, {"ok": True, "sent": 0})
            rc, out = h.run(jst(2026, 10, 13, 17, 0), expected_snapshot_date="2026-10-13")
            self.assertEqual(rc, 1, out)
            self.assertEqual(self.ledger(h), [])


class TestMailSubject(Base):
    def test_subject(self):
        with Harness() as h:
            h.run(jst(2026, 10, 13, 17, 0), expected_snapshot_date="2026-10-13")
            self.assertEqual({m["subject"] for m in h.server.email_calls},
                             {"【Kabu Note】本日のシグナル配信について"})


class TestAudience(Base):
    """受信者の絞り込み。未設定は誰にも送らない"""

    def test_unset_or_invalid_allowlist_sends_nothing(self):
        def incomplete(t):
            t["screener_snapshots"][-1]["is_incomplete"] = True

        for allowlist in (None, "", "  ", " , ", f"*,{U1}"):
            for broken in (False, True):
                with self.subTest(allowlist=allowlist, broken=broken):
                    tables = ts.make_tables()
                    if broken:
                        incomplete(tables)
                    with Harness(tables, allowlist=allowlist) as h:
                        rc, out = h.run(jst(2026, 10, 9, 19, 0))
                        self.assertEqual(rc, 1, out)
                        self.assertEqual(h.server.push_calls, [])
                        self.assertEqual(h.server.email_calls, [])
                        self.assertEqual(h.server.non_get_since(), [])

    def test_allowlist_limits_personal_and_broadcast_and_mail(self):
        with Harness(allowlist=f" {U2} ") as h:
            h.run(jst(2026, 10, 9, 18, 0))
            self.assertEqual(pairs(h.server.sent()), {(U2, f"kabu-{C4}-danger")})
        with Harness(allowlist=U2) as h:
            h.run(jst(2026, 10, 13, 17, 0), expected_snapshot_date="2026-10-13")
            sent = h.server.sent()
            self.assertEqual([n.get("user_id") for n in sent], [U2])
            self.assertFalse(any("broadcast" in n for n in sent))
            self.assertEqual([m["to"] for m in h.server.email_calls], [[ts.EMAILS[U2]]])

    def test_broadcast_only_for_everyone(self):
        with Harness() as h:
            h.run(jst(2026, 10, 13, 17, 0), expected_snapshot_date="2026-10-13")
            (notice,) = h.server.sent()
            self.assertIs(notice["broadcast"], True)
            self.assertNotIn("user_id", notice)
            self.assertEqual(notice["url"], "/dashboard")
        with Harness() as h:
            h.run(jst(2026, 10, 9, 18, 0))
            self.assertFalse(any("broadcast" in n for n in h.server.sent()))

    def test_urls(self):
        with Harness() as h:
            h.run(jst(2026, 10, 9, 18, 0))
            urls = {(n["user_id"], n["tag"]): n["url"] for n in h.server.sent()}
            self.assertEqual(urls.pop((U1, f"kabu-{ts.C6}-unavailable")), "/watchlist")
            self.assertEqual(set(urls.values()), {"/stocks"})


class TestQuietHours(Base):
    """B8 静音時間帯"""

    def test_nothing_is_sent_or_recorded(self):
        for now in QUIET_TIMES:
            for expected in (S, "2026-10-13"):
                with self.subTest(now=now.isoformat(), expected=expected), Harness() as h:
                    rc, out = h.run(now, expected_snapshot_date=expected)
                    self.assertEqual(rc, 1, out)
                    self.assertIn("静音時間帯", out)
                    self.assertEqual(h.server.push_calls, [])
                    self.assertEqual(h.server.email_calls, [])
                    self.assertEqual(h.server.non_get_since(), [])
                    self.finish(h)

    def test_rerun_after_quiet_hours_delivers(self):
        with Harness() as h:
            h.run(jst(2026, 10, 10, 0, 30))
            rc, out = h.run(jst(2026, 10, 10, 7, 0))
            self.assertEqual(rc, 0, out)
            self.assertEqual(len(h.server.sent()), 6)


class TestFreshnessGuard(Base):
    """B9 鮮度ガード"""

    def check_no_delivery(self, tables, reason, **setup):
        with Harness(tables) as h:
            h.server.fail.update(setup)
            rc, out = h.run(jst(2026, 10, 9, 19, 0), expected_snapshot_date=S)
            self.assertEqual(rc, 1, out)
            self.assertIn(reason, out)
            self.assertEqual([n["tag"] for n in h.server.sent()], ["kabu-signal-no-delivery"])
            self.assertEqual(len(h.server.email_calls), 2)
            self.assertEqual(self.ledger(h), [(S, "no_delivery", "sent", 1, "all", 0)])
            self.finish(h)

    def test_no_snapshot(self):
        tables = ts.make_tables()
        tables["screener_snapshots"] = []
        self.check_no_delivery(tables, "スナップショットが存在しない")

    def test_fetch_error(self):
        with Harness() as h:
            h.server.fail[("GET", "screener_snapshots")] = 500
            rc, out = h.run(jst(2026, 10, 9, 19, 0), expected_snapshot_date=S)
            self.assertEqual(rc, 1, out)
            self.assertIn("HTTP 500", out)
            self.assertEqual([n["tag"] for n in h.server.sent()], ["kabu-signal-no-delivery"])

    def test_incomplete(self):
        tables = ts.make_tables()
        tables["screener_snapshots"][-1]["is_incomplete"] = True
        self.check_no_delivery(tables, "不完全フラグ")

    def test_coverage_threshold(self):
        # 取得6件。期待12件(50%)は合格、13件は不合格
        tables = ts.make_tables()
        tables["screener_snapshots"][-1]["success_count"] = 13
        self.check_no_delivery(tables, "件数が不足")
        tables["screener_snapshots"][-1]["success_count"] = 12
        with Harness(tables) as h:
            self.assertEqual(h.run(jst(2026, 10, 9, 19, 0))[0], 0)

    def test_no_candidates(self):
        tables = ts.make_tables()
        for row in tables["screener_stock_snapshots"]:
            row["jvqm_score"] = None
        self.check_no_delivery(tables, "判定対象の銘柄が0件")

    def test_newer_snapshot_than_expected_passes(self):
        with Harness() as h:
            rc, out = h.run(jst(2026, 10, 9, 19, 0), expected_snapshot_date="2026-10-08")
            self.assertEqual(rc, 0, out)
            self.assertEqual(len(h.server.sent()), 6)

    def test_holiday_snapshot_only_warns(self):
        tables = ts.make_tables("2026-10-10")
        with Harness(tables) as h:
            rc, out = h.run(jst(2026, 10, 10, 12, 0))
            self.assertEqual(rc, 0, out)
            self.assertIn("休場日です", out)


class TestLogs(Base):
    """B7 公開ログに個人データ・秘密・金額を出さない"""

    def assert_clean(self, out):
        needles = [U1, U2, U1[:8], U2[:8], ts.FAKE_SERVICE_KEY, ts.FAKE_CRON_SECRET,
                   ts.FAKE_RESEND_KEY, ts.FAKE_SUPABASE_URL, "fake-push.test",
                   "架空", "損益率", "現値", "¥", "%"]
        needles += list(ts.CODES) + list(ts.MONEY_MARKERS) + list(ts.EMAILS.values())
        for needle in needles:
            self.assertEqual(out.count(needle), 0, f"ログに {needle!r}:\n{out}")

    def test_all_paths(self):
        cases = [
            (dict(), {}),
            (dict(dry_run=True), {}),
            (dict(force_resend=True), {}),
            (dict(expected_snapshot_date="2026-10-13"), {}),
            (dict(), {("GET", "kabu_note_deliveries"): 500, ("POST", "kabu_note_deliveries"): 500}),
        ]
        for table in ("screener_snapshots", "screener_stock_snapshots", "watchlist", "holdings",
                      "pnl_alert_settings", "account_entitlements"):
            cases.append((dict(), {("GET", table): 500}))
            cases.append((dict(expected_snapshot_date="2026-10-13"), {("GET", table): 500}))
        for kwargs, fail in cases:
            with self.subTest(kwargs=kwargs, fail=fail), Harness() as h:
                h.server.fail.update(fail)
                self.assert_clean(h.run(jst(2026, 10, 9, 19, 0), **kwargs)[1])

    def test_unexpected_exception_does_not_leak_values(self):
        for column, value in (("cost_price", "98765円"), ("take_profit_pct", "81234%")):
            tables = ts.make_tables()
            tables["holdings"][0][column] = value
            with self.subTest(column=column), Harness(tables) as h:
                rc, out = h.run(jst(2026, 10, 9, 19, 0))
                self.assertEqual(rc, 1)
                self.assertIn("処理を中断しました: ValueError", out)
                self.assertNotIn("Traceback", out)
                self.assert_clean(out)
                self.assertEqual(h.server.non_get_since(), [])

    def test_server_response_body_is_not_logged(self):
        with Harness() as h:
            h.server.push_response = (500, {"error": U1, "sent": U2, "failed": 3})
            _, out = h.run(jst(2026, 10, 9, 19, 0))
            self.assertIn("HTTP 500 failed=3", out)
            self.assert_clean(out)


class TestRequiredSettings(Base):
    def test_missing_supabase_env(self):
        with Harness(env={"SUPABASE_URL": ""}) as h:
            rc, out = h.run(jst(2026, 10, 9, 19, 0))
            self.assertEqual(rc, 1, out)
            self.assertEqual(h.server.log, [])

    def test_missing_send_settings(self):
        with Harness(env={"CRON_SECRET": ""}) as h:
            rc, out = h.run(jst(2026, 10, 9, 19, 0))
            self.assertEqual(rc, 1, out)
            self.assertEqual(h.server.non_get_since(), [])

    def test_mail_is_skipped_without_settings(self):
        with Harness(resend=False) as h:
            _, out = h.run(jst(2026, 10, 13, 17, 0), expected_snapshot_date="2026-10-13")
            self.assertIn("スキップします", out)
            self.assertEqual(h.server.email_calls, [])
            self.assertEqual(h.server.calls_to("account_entitlements"), [])


if __name__ == "__main__":
    unittest.main()
