"""
通知バッチのテスト共通部品(偽 Supabase・偽送信 API・偽 Resend・架空データ)。

requests の HTTP 層(HTTPAdapter.send)を差し替え、実際に組み立てられたリクエストを
偽サーバーが受け取る。未登録の URL は失敗させて unexpected に記録し、名前解決も
塞ぐ(実ネットワークに出ないことの担保)。環境変数はテストごとに偽の値を設定する。
データはすべて架空。
"""

import contextlib
import copy
import io
import json
import os
import socket
import sys
from datetime import datetime
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent / "notify"))

import requests  # noqa: E402
from requests.adapters import HTTPAdapter  # noqa: E402

import main as notify_main  # noqa: E402
import rest_utils  # noqa: E402
import snapshot as snapshot_mod  # noqa: E402

FAKE_SUPABASE_URL = "https://fake-supabase.test"
FAKE_PUSH_URL = "https://fake-push.test/api/push/send"
FAKE_RESEND_URL = "https://api.resend.com/emails"
FAKE_SERVICE_KEY = "fake-service-key-0123456789"
FAKE_CRON_SECRET = "fake-cron-secret-abcdef"
FAKE_RESEND_KEY = "fake-resend-key-xyz987"

S = "2026-10-09"  # 架空のデータ基準日(金曜)

U1 = "11111111-aaaa-bbbb-cccc-000000000001"
U2 = "22222222-aaaa-bbbb-cccc-000000000002"
EMAILS = {U1: "user1@example.test", U2: "user2@example.test"}

# ログに出てはいけない目印(架空の銘柄コード・単価)
CODES = ("7701", "7702", "7703", "7704", "7705", "7706", "7707")
C1, C2, C3, C4, C5, C6, C7 = CODES
MONEY_MARKERS = ("81234", "81,234", "65000", "65,000", "98765", "98,765", "24.9")


def jst(y, m, d, hh=0, mm=0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=snapshot_mod.JST)


def stock_row(date_, code, name, close=1000.0, score=50.0, ok=True, **flags):
    row = {
        "snapshot_date": date_, "code": code, "name": name, "close_price": close,
        "jvqm_score": score, "fetch_success": ok, "crash_alert_1d": False, "pct_change_1d": 0.5,
        "dead_cross": False, "ma200_breakdown": False, "ichimoku_bearish": False,
        "bb_lower_break": False, "obv_downtrend": False, "volume_surge_down": False,
    }
    row.update(flags)
    return row


def day_rows_for(date_):
    return [
        stock_row(date_, C1, "架空A", 81234.0),
        stock_row(date_, C2, "架空B", 2000.0, dead_cross=True, obv_downtrend=True),
        stock_row(date_, C3, "架空C", 3000.0),
        stock_row(date_, C4, "架空D", 500.0, crash_alert_1d=True, pct_change_1d=-8.2),
        stock_row(date_, C5, "架空E", 4000.0, ma200_breakdown=True),
        stock_row(date_, C7, "架空G", 700.0, score=None),           # 判定対象外
        stock_row(date_, C6, "架空F", None, ok=False),              # 取得失敗
    ]


def history_rows():
    rows = [
        stock_row("2026-10-08", C2, "架空B", dead_cross=True, obv_downtrend=True),
        stock_row("2026-10-07", C2, "架空B", dead_cross=True),
        stock_row("2026-10-06", C2, "架空B"),
        stock_row("2026-09-10", C2, "架空B", dead_cross=True),   # 窓の外
        stock_row("2026-10-13", C2, "架空B"),                    # 基準日より後
    ]
    rows += [stock_row(d, C5, "架空E", ma200_breakdown=True)
             for d in ("2026-10-08", "2026-10-07", "2026-10-06", "2026-10-05")]
    rows += [stock_row("2026-09-01", C5, "架空E", ma200_breakdown=True)]
    return rows


def _holding(i, uid, code, cost, long_term=False, up=None, down=None):
    return {"id": i, "user_id": uid, "code": code, "is_long_term": long_term, "cost_price": cost,
            "take_profit_pct": up, "stop_loss_pct": down}


def make_tables(snapshot_date=S, with_history=True):
    stock_rows = day_rows_for(snapshot_date)
    if with_history:
        stock_rows += history_rows()
    ok_count = sum(1 for r in day_rows_for(snapshot_date) if r["fetch_success"])
    return {
        "screener_snapshots": [
            {"snapshot_date": d, "is_incomplete": False, "success_count": ok_count,
             "total_scanned": ok_count + 1}
            for d in ("2026-10-08", snapshot_date)
        ],
        "screener_stock_snapshots": stock_rows,
        "watchlist": [
            {"id": 1, "user_id": U1, "code": C1},
            {"id": 2, "user_id": U1, "code": C6},
        ],
        "holdings": [
            _holding(1, U1, C2, 1900),
            _holding(2, U1, C1, 65000),          # +24.97% → 一括設定の +20% に到達
            _holding(3, U1, C4, 520),
            _holding(4, U1, C5, 4100),
            _holding(5, U2, C1, 98765),
            _holding(6, U2, C2, 1900, long_term=True),
            _holding(7, U2, C3, 3000),
            _holding(8, U2, C4, 500),
        ],
        "pnl_alert_settings": [{"user_id": U1, "take_profit_pct": 20.0, "stop_loss_pct": 10.0}],
        "kabu_note_deliveries": [],
        "account_entitlements": [{"id": U1, "plan": "basic"}, {"id": U2, "plan": "premium"}],
    }


# 期待する個別通知(user_id, tag)。テスト内で独立に決めた期待値
EXPECTED_PERSONAL = {
    (U1, f"kabu-{C2}-sell"),
    (U1, f"kabu-{C5}-sell"),
    (U1, f"kabu-{C1}-pnl"),
    (U1, f"kabu-{C4}-danger"),
    (U1, f"kabu-{C6}-unavailable"),
    (U2, f"kabu-{C4}-danger"),
}


def _norm(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    return "null" if v is None else str(v)


class FakeServer:
    def __init__(self, tables):
        self.tables = copy.deepcopy(tables)
        self.log: list[dict] = []
        self.unexpected: list[str] = []
        self.push_calls: list[dict] = []   # {"signals": [...], "ok": bool}
        self.email_calls: list[dict] = []
        self.fail: dict = {}               # (METHOD, table) -> HTTPステータス
        self.flaky: dict = {}              # (METHOD, table) -> [残り回数, HTTPステータス または 例外]
        self.push_response = (200, None)   # (status, body)。body が None なら成功応答

    def rows(self, table):
        return self.tables.get(table, [])

    def mark(self):
        return len(self.log)

    def non_get_since(self, mark=0):
        return [r for r in self.log[mark:] if r["method"] != "GET"]

    def calls_to(self, table):
        return [r for r in self.log if r["table"] == table]

    def sent(self):
        return [n for c in self.push_calls if c["ok"] for n in c["signals"]]

    @staticmethod
    def _response(request, status, payload=None):
        r = requests.Response()
        r.status_code = status
        r.reason = "FAKE"
        r._content = b"" if payload is None else json.dumps(payload).encode("utf-8")
        r.encoding = "utf-8"
        r.url = request.url
        r.request = request
        return r

    def send(self, request):
        parsed = urlsplit(request.url)
        params = parse_qsl(parsed.query, keep_blank_values=True)
        body = request.body.decode("utf-8") if isinstance(request.body, bytes) else request.body
        entry = {"method": request.method, "path": parsed.path, "host": parsed.netloc,
                 "params": params, "body": body, "table": None,
                 "headers": {k.lower(): v for k, v in request.headers.items()}}
        self.log.append(entry)

        if f"https://{parsed.netloc}" == FAKE_SUPABASE_URL:
            return self._supabase(request, parsed, params, body, entry)
        if request.url == FAKE_PUSH_URL and request.method == "POST":
            entry["table"] = "<push>"
            return self._push(request, body)
        if request.url == FAKE_RESEND_URL and request.method == "POST":
            entry["table"] = "<resend>"
            self.email_calls.append(json.loads(body))
            return self._response(request, 200, {"id": "fake"})
        self.unexpected.append(f"{request.method} {parsed.netloc}{parsed.path}")
        raise requests.exceptions.ConnectionError("blocked by FakeServer")

    def _push(self, request, body):
        if request.headers.get("Authorization") != f"Bearer {FAKE_CRON_SECRET}":
            return self._response(request, 401, {"error": "Unauthorized"})
        signals = json.loads(body)["signals"]
        status, payload = self.push_response
        if payload is None:
            payload = {"ok": True, "sent": len(signals), "failed": 0, "blocked": 0,
                       "expired": 0, "skipped": 0}
        self.push_calls.append({"signals": signals,
                                "ok": status == 200 and payload.get("ok") is True})
        return self._response(request, status, payload)

    def _supabase(self, request, parsed, params, body, entry):
        if request.headers.get("apikey") != FAKE_SERVICE_KEY:
            return self._response(request, 401, {"message": "invalid key"})
        if parsed.path.startswith("/auth/v1/admin/users/"):
            entry["table"] = "<auth-users>"
            uid = parsed.path.rsplit("/", 1)[1]
            if uid in EMAILS:
                return self._response(request, 200, {"id": uid, "email": EMAILS[uid]})
            return self._response(request, 404, {"message": "not found"})
        table = parsed.path.removeprefix("/rest/v1/")
        entry["table"] = table
        status = self.fail.get((request.method, table))
        flaky = self.flaky.get((request.method, table))
        if flaky and flaky[0] > 0:
            flaky[0] -= 1
            if isinstance(flaky[1], Exception):
                raise flaky[1]
            status = flaky[1]
        if status:
            return self._response(request, status, {"message": "simulated failure"})
        if table not in self.tables:
            return self._response(request, 404, {"message": "relation does not exist"})
        if request.method == "GET":
            return self._get(request, table, params)
        if request.method == "POST":
            return self._post(request, table, params, body)
        return self._response(request, 405, {"message": "method not allowed"})

    def _get(self, request, table, params):
        rows = list(self.tables[table])
        first: dict = {}
        for k, v in params:
            first.setdefault(k, v)
            if k in ("select", "order", "limit"):
                continue
            op, _, val = v.partition(".")
            if op == "eq":
                rows = [r for r in rows if _norm(r.get(k)) == val]
            elif op == "gte":
                rows = [r for r in rows if _norm(r.get(k)) >= val]
            elif op == "lte":
                rows = [r for r in rows if _norm(r.get(k)) <= val]
            elif op == "in":
                vals = val.strip("()").split(",")
                rows = [r for r in rows if _norm(r.get(k)) in vals]
            else:
                raise AssertionError(f"FakeServer: 未対応のフィルタ {k}={v}")
        if "order" in first:
            for spec in reversed(first["order"].split(",")):
                col, _, direction = spec.partition(".")
                rows.sort(key=lambda r, c=col: (r.get(c) is None, r.get(c)),
                          reverse=direction == "desc")
        rng = request.headers.get("Range")
        if rng:
            lo, _, hi = rng.partition("-")
            rows = rows[int(lo):int(hi) + 1]
        if "limit" in first:
            rows = rows[:int(first["limit"])]
        if first.get("select", "*") != "*":
            cols = first["select"].split(",")
            rows = [{c: r.get(c) for c in cols} for r in rows]
        return self._response(request, 200, copy.deepcopy(rows))

    def _post(self, request, table, params, body):
        row = json.loads(body)
        keys = dict(params).get("on_conflict", "").split(",")
        if "resolution=merge-duplicates" not in request.headers.get("Prefer", "") or keys == [""]:
            return self._response(request, 400, {"message": "upsert required"})
        for existing in self.tables[table]:
            if all(existing.get(k) == row.get(k) for k in keys):
                existing.update(row)
                break
        else:
            self.tables[table].append(row)
        return self._response(request, 201)


class Harness:
    """偽サーバーと偽の環境変数を組み込んだ実行環境。"""

    def __init__(self, tables=None, allowlist="*", resend=True, env=None):
        self.server = FakeServer(tables if tables is not None else make_tables())
        self.env = {
            "SUPABASE_URL": FAKE_SUPABASE_URL,
            "SUPABASE_SERVICE_ROLE_KEY": FAKE_SERVICE_KEY,
            "PUSH_SEND_API_URL": FAKE_PUSH_URL,
            "CRON_SECRET": FAKE_CRON_SECRET,
        }
        if allowlist is not None:
            self.env["NOTIFY_ALLOWLIST"] = allowlist
        if resend:
            self.env["RESEND_API_KEY"] = FAKE_RESEND_KEY
            self.env["RESEND_FROM_EMAIL"] = "notify@example.test"
        self.env.update(env or {})
        self.stack = contextlib.ExitStack()

    def __enter__(self):
        server = self.server
        managed = ("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "PUSH_SEND_API_URL", "CRON_SECRET",
                   "NOTIFY_ALLOWLIST", "RESEND_API_KEY", "RESEND_FROM_EMAIL", "DRY_RUN",
                   "FORCE_RESEND", "EXPECTED_SNAPSHOT_DATE", "GITHUB_RUN_ID")
        self.stack.enter_context(mock.patch.dict(os.environ))
        for key in managed:
            os.environ.pop(key, None)
        os.environ.update(self.env)

        def fake_send(adapter, request, **kwargs):
            return server.send(request)

        def no_network(*args, **kwargs):
            raise AssertionError("テスト中に実ネットワークへ接続しようとした")

        self.stack.enter_context(mock.patch.object(HTTPAdapter, "send", fake_send))
        self.stack.enter_context(mock.patch.object(socket, "getaddrinfo", no_network))
        self.stack.enter_context(mock.patch.object(rest_utils, "RETRY_DELAYS", (0, 0)))
        return self

    def __exit__(self, *exc):
        self.stack.close()
        return False

    def run(self, now, **kwargs):
        """(終了コード, 標準出力+標準エラー)。dry_run の既定は False(テストの都合)。"""
        kwargs.setdefault("dry_run", False)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = notify_main.main(now=now, **kwargs)
        return rc, buf.getvalue()


def pairs(notifs):
    return {(n.get("user_id"), n["tag"]) for n in notifs}


def contents(notifs):
    return sorted((n.get("user_id") or "", n["tag"], n["title"], n["body"], n["url"]) for n in notifs)
