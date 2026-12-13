"""
Kabu Note の通知バッチ(.github/workflows/daily_notify.yml から実行)。

基準日の考え方:
  配信の単位は最新スナップショットの取引日 S。同じ S は台帳を見て1回だけ配信する。
  期待取引日 T は EXPECTED_SNAPSHOT_DATE があればそれ、無ければカレンダーから求め、
  S<T や不完全なデータは「本日配信なし」を T ごとに1回通知して非ゼロ終了する。
  ただし T の配信記録(delivery)があれば「本日配信なし」は送らない。
  Push が一部失敗しても1件でも送れていれば記録し(全員への再送を防ぐ)、非ゼロ終了する。
  起動時刻は、T の既定値・静音時間帯の判定・台帳の記録時刻・ログにだけ使う。

環境変数:
  DRY_RUN                 false を明示したときだけ書き込み・送信をする(未設定は DRY)
  FORCE_RESEND            true なら配信済みでも再送する
  EXPECTED_SNAPSHOT_DATE  期待するデータ基準日 YYYY-MM-DD(任意)
  NOTIFY_ALLOWLIST        受信者(audience.py)。未設定なら誰にも送らない
  SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, PUSH_SEND_API_URL, CRON_SECRET
  RESEND_API_KEY, RESEND_FROM_EMAIL(任意)

このリポジトリは公開のため、ログには日付・件数・経路・HTTP ステータスだけを出す。
"""

import os
import sys
import traceback
from datetime import date, datetime

import audience as audience_mod
import ledger
import mailer
import matcher
import messages
import sender
import snapshot as snapshot_mod
from rest_utils import describe_error, supabase_headers, supabase_url

NO_DELIVERY_REASON = "スクリーニングデータの準備が完了しませんでした"

# 静音時間帯(JST)。この時間帯は送信せず、台帳にも記録せず、非ゼロ終了する
QUIET_HOURS_START = 23
QUIET_HOURS_END = 7

KIND_LABELS = (("-sell", "手仕舞い"), ("-pnl", "損益"), ("-danger", "急落"), ("-unavailable", "取得不可"))


def is_quiet_hours(now: datetime) -> bool:
    hour = snapshot_mod.to_jst(now).hour
    return hour >= QUIET_HOURS_START or hour < QUIET_HOURS_END


def count_by_kind(notifications: list[dict]) -> str:
    parts = [f"{label}{sum(1 for n in notifications if n['tag'].endswith(suffix))}"
             for suffix, label in KIND_LABELS]
    users = len({n["user_id"] for n in notifications})
    return f"合計{len(notifications)}件（{' / '.join(parts)}）ユーザー数{users}"


def _env_true(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _env_dry_run() -> bool:
    """未設定・不明な値は DRY にする(false の明示だけで実行する)。"""
    return os.environ.get("DRY_RUN", "").strip().lower() not in ("0", "false", "no", "off")


class Job:
    def __init__(self, now, dry_run, force_resend, expected, run_id, audience):
        self.now = now
        self.dry_run = dry_run
        self.force_resend = force_resend
        self.expected = expected
        self.run_id = run_id
        self.audience = audience
        self.log_read_failed = False
        self._unreadable: set = set()
        self._rows: dict = {}
        self._announced: set = set()

    # ---- 台帳 ----
    def lookup(self, target_date: str, kind: str) -> dict | None:
        """同じキーは1回だけ読む。読めない場合は未配信として続行する(fail-open)。"""
        key = (target_date, kind)
        if key not in self._rows:
            row = None
            try:
                row = ledger.get(target_date, kind)
                state = "記録なし" if not row else (
                    f"記録あり(経路={row.get('route')}, 件数={row.get('notification_count')}, "
                    f"範囲={row.get('scope')})")
                print(f"[診断] 配信台帳 {kind} {target_date}: {state}")
            except ledger.LedgerUnavailable as e:
                self.log_read_failed = True
                self._unreadable.add(key)
                print(f"【警告】配信台帳を確認できませんでした: {e}。二重配信の可能性があります（処理は続行します）")
            self._rows[key] = row
        return self._rows[key]

    def already_done(self, target_date: str, kind: str) -> bool:
        row = self.lookup(target_date, kind)
        covered = ledger.covers(row, self.audience.scope)
        if covered and not self.force_resend:
            return True
        if row and (target_date, kind) not in self._announced:
            self._announced.add((target_date, kind))
            if covered:
                print(f"[強制再送] {kind} {target_date} を再送します"
                      f"（resend_count={int(row.get('resend_count') or 0) + 1}）")
            else:
                print("[診断] 記録は許可リストの範囲のみのため、全員向けには未配信として扱います")
        return False

    def record(self, target_date: str, kind: str, route: str, count: int) -> bool:
        row = self.lookup(target_date, kind)
        scope = self.audience.scope
        if (target_date, kind) in self._unreadable and scope != "all":
            # 全員向けの記録を下げてしまう恐れがあるので書かない
            print("【警告】配信台帳を確認できないため記録しません。再実行すると二重配信になります")
            return False
        if row and row.get("scope") == "all":
            scope = "all"  # 一度全員に配信した記録は下げない
        resend = int((row or {}).get("resend_count") or 0)
        if self.force_resend and row:
            resend += 1
        ok = ledger.record(target_date, kind, route, count, scope, self.run_id, self.now, resend)
        if ok:
            print(f"[INFO] 配信台帳に記録しました: {kind} {target_date} 経路={route} 件数={count}")
        else:
            print("【警告】配信台帳への記録に失敗しました。再実行すると二重配信になります")
        return ok

    def exit_code(self, rc: int = 0) -> int:
        if self.log_read_failed:
            print("[ERROR] 配信台帳を確認できなかったため、非ゼロ終了します")
            return 1
        return rc

    def refuse_to_send(self) -> str | None:
        """実送信できない理由。送れるなら None。"""
        if self.audience.mode == audience_mod.NOBODY:
            return "受信者の設定(NOTIFY_ALLOWLIST)が無いため送信しません"
        if is_quiet_hours(self.now):
            return "静音時間帯(23:00〜07:00 JST)のため送信しません。07:00 以降に再実行してください"
        return None

    # ---- 本日配信なし ----
    def no_delivery(self, detail: str) -> int:
        """「本日配信なし」を T ごとに1回通知する。常に非ゼロ終了。"""
        print(f"[ERROR] {detail}のため本日は配信を見送ります")
        target = self.expected.isoformat()
        # 配信済みの日に「配信なし」は事実と逆になる(範囲や force_resend に関係なく送らない)
        if self.lookup(target, "delivery"):
            print(f"[配信済み] {target} は配信の記録があるため「本日配信なし」は送りません")
            return 1
        row = self.lookup(target, "no_delivery")
        mail_done = (not self.force_resend and ledger.covers(row, self.audience.scope)
                     and row.get("route") == "none")
        if mail_done:
            print("[診断] メールは送信済みのため、Push だけ再試行します")
        elif self.already_done(target, "no_delivery"):
            print(f"[通知済み] {target} の「本日配信なし」は通知済みのため再送しません")
            return 1
        verified = True
        if self.audience.mode == audience_mod.LIST:
            try:
                if self.no_recipient_matches(matcher.fetch_user_code_map()):
                    return 1
            except Exception as e:
                verified = False
                print(f"[WARN] 許可リストの利用者を確認できませんでした({describe_error(e)})")
        if self.dry_run:
            print(f"[DRY_RUN] 書込みスキップ: 「本日配信なし」通知・メール・台帳（宛先={self.audience.describe()}）")
            return 1
        refusal = self.refuse_to_send()
        if refusal:
            print(f"【エラー】{refusal}")
            return 1
        notices = self.audience.address(messages.build_no_delivery_notification(NO_DELIVERY_REASON))
        result = sender.send(notices)
        # 利用者を確認できていないときは、実際に1件以上送れた場合だけ記録する
        pushed = result.sent > 0 or (result.ok and verified)
        if not result.ok:
            print("[ERROR] 「本日配信なし」通知の送信に失敗しました（一部または全部）")
        if pushed:
            self.record(target, "no_delivery", "sent", len(notices))
        mailed = 0 if mail_done else mailer.send_failure_email(NO_DELIVERY_REASON, self.audience)
        # メールだけ送れた場合も残し、再実行でメールを重ねない(既存の記録は上書きしない)
        if not pushed and mailed and (row is None or row.get("route") == "none"):
            self.record(target, "no_delivery", "none", 0)
        return 1

    def no_recipient_matches(self, user_map: dict) -> bool:
        """許可リストの誰も保有・ウォッチリストに無ければ True(ID の誤りを疑い、送らない)。"""
        if self.audience.mode != audience_mod.LIST or self.audience.ids & user_map.keys():
            return False
        print("【エラー】許可リストに一致する利用者が0人のため、送信も記録もしません")
        return True

    # ---- 本体 ----
    def run(self) -> int:
        expected = self.expected
        peek = None
        try:
            peek = snapshot_mod.fetch_latest_meta()
        except Exception as e:
            print(f"[WARN] 最新スナップショットの確認に失敗しました({describe_error(e)})。鮮度ガードで再試行します")
        peek_date = str(peek.get("snapshot_date")) if peek else None
        print(f"[診断] データ基準日={peek_date or 'なし'} / 期待取引日={expected.isoformat()} / "
              f"起動={self.now.strftime('%Y-%m-%d %H:%M')} JST / 宛先={self.audience.describe()}")

        peek_day = None
        if peek_date:
            try:
                peek_day = date.fromisoformat(peek_date)
            except ValueError:
                print("【警告】データ基準日の形式が不正です")
        if peek_day and snapshot_mod.is_market_holiday(peek_day):
            print(f"【警告】データ基準日={peek_date} は休場日です（配信の可否には影響しません）")

        # 期待取引日に届いている S が配信済みならここで終了(再実行・手動の重複)
        if peek_day and peek_day >= expected and self.already_done(peek_date, "delivery"):
            print(f"[配信済み] データ基準日={peek_date} は配信済みのため再配信しません")
            return self.exit_code()

        snapshot, stocks, reason = snapshot_mod.check_fresh(expected)
        if reason:
            print(f"[鮮度ガード] 不合格({reason})")
            return self.no_delivery("鮮度ガード不合格")

        s = str(snapshot["snapshot_date"])
        if self.already_done(s, "delivery"):
            print(f"[配信済み] データ基準日={s} は配信済みのため再配信しません")
            return self.exit_code()

        candidates = snapshot_mod.build_candidates(stocks)
        print(f"[INFO] スナップショット {s}: {len(stocks)} 銘柄 / 判定対象 {len(candidates)} 銘柄")
        if not candidates:
            return self.no_delivery("判定対象の銘柄が0件")

        user_map = matcher.fetch_user_code_map()
        if self.no_recipient_matches(user_map):
            return 1
        everyone = matcher.collect_notifications(user_map, candidates, s)
        recipients = self.audience.filter(everyone)
        print(f"[件数] 許可リスト適用前: {count_by_kind(everyone)}")
        print(f"[件数] 許可リスト適用後: {count_by_kind(recipients)}")
        unknown = len(self.audience.ids - user_map.keys())
        if unknown:
            print(f"【警告】許可リストのうち {unknown} 人は保有・ウォッチリストのデータがありません")

        refusal = self.refuse_to_send()
        if self.dry_run:
            if refusal:
                route = f"送信しない（{refusal}）"
            else:
                route = "sent" if recipients else "none"
            print(f"[DRY_RUN] 予定経路={route}")
            print("[DRY_RUN] 書込みスキップ: Push送信・配信台帳")
            return self.exit_code()

        if refusal:
            print(f"【エラー】{refusal}")
            return 1

        rc = 0
        if not recipients:
            print("[Push] 通知対象なし")
            if not self.record(s, "delivery", "none", 0):
                rc = 1
        else:
            result = sender.send(recipients)
            if result.ok or result.sent > 0:
                if not self.record(s, "delivery", "sent", len(recipients)):
                    rc = 1
                if not result.ok:
                    print("[ERROR] Push通知の一部を送信できませんでした。再実行では再送しません"
                          "（全員に送り直すには force_resend）")
                    rc = 1
            else:
                # 1件も送れていないので記録しない(再実行で送る)
                print("[ERROR] Push通知の送信に失敗しました")
                rc = 1
        return self.exit_code(rc)


def main(now: datetime | None = None, dry_run: bool | None = None,
         force_resend: bool | None = None, expected_snapshot_date: str | None = None,
         run_id: str | None = None) -> int:
    """終了コードを返す(0=正常、1=異常あり)。引数はテストで注入する(省略時は環境変数)。"""
    now = snapshot_mod.to_jst(now)
    dry_run = _env_dry_run() if dry_run is None else bool(dry_run)
    force_resend = _env_true("FORCE_RESEND") if force_resend is None else bool(force_resend)
    if expected_snapshot_date is None:
        expected_snapshot_date = os.environ.get("EXPECTED_SNAPSHOT_DATE", "")
    if run_id is None:
        run_id = os.environ.get("GITHUB_RUN_ID") or None

    print(f"--- 通知バッチ開始: {now.strftime('%Y-%m-%d %H:%M:%S')} JST ---")
    if dry_run:
        print("[DRY_RUN] 読み取り専用モードです。送信・メール・台帳への書き込みはしません")
    try:
        expected = snapshot_mod.parse_expected_snapshot_date(expected_snapshot_date)
    except ValueError:
        print("【エラー】EXPECTED_SNAPSHOT_DATE が不正です(YYYY-MM-DD)。何もせず終了します")
        return 1
    audience = audience_mod.Audience.parse(os.environ.get("NOTIFY_ALLOWLIST"))
    if audience.mode == audience_mod.INVALID:
        print("【エラー】NOTIFY_ALLOWLIST の形式が不正です(* だけ、または半角カンマ区切りのユーザーID)。"
              "何もせず終了します")
        return 1
    if not supabase_url() or not supabase_headers()["apikey"]:
        print("【エラー】SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY が未設定です")
        return 1

    try:
        if expected is None:
            expected = snapshot_mod.expected_trading_date(now)
        return Job(now, dry_run, force_resend, expected, run_id, audience).run()
    except Exception as e:
        # 例外の文言とトレースバックには URL(銘柄コードの一覧)や値が含まれうるので出さない
        frame = traceback.extract_tb(e.__traceback__)[-1]
        print(f"【エラー】処理を中断しました: {describe_error(e)} "
              f"at {os.path.basename(frame.filename)}:{frame.lineno}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
