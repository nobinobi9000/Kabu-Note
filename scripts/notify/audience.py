"""
受信者の絞り込み(secret NOTIFY_ALLOWLIST)。

  未設定・空        誰にも送らない
  *                 全員
  id1,id2,...       列挙した利用者だけ(ID は UUID。区切りは半角カンマ)
UUID でない値や * と ID の混在は誤り(INVALID)として、呼び出し側が非ゼロ終了する。
ID はログに出さない。
"""

import re

ALL = "all"
LIST = "list"
NOBODY = "nobody"
INVALID = "invalid"

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class Audience:
    def __init__(self, mode: str, ids: frozenset = frozenset()):
        self.mode = mode
        self.ids = ids

    @classmethod
    def parse(cls, value: str | None) -> "Audience":
        parts = [p.strip() for p in (value or "").split(",") if p.strip()]
        if parts == ["*"]:
            return cls(ALL)
        if not parts:
            return cls(NOBODY)
        ids = frozenset(p.lower() for p in parts)  # DB の user_id は小文字
        if not all(_UUID.fullmatch(i) for i in ids):
            return cls(INVALID)
        return cls(LIST, ids)

    @property
    def scope(self) -> str:
        """配信台帳に記録する範囲。"""
        return "all" if self.mode == ALL else "allowlist"

    def describe(self) -> str:
        if self.mode == ALL:
            return "全員"
        if self.mode == LIST:
            return f"許可リスト({len(self.ids)}人)"
        return "受信者の設定なし(誰にも送らない)"

    def allows(self, user_id: str) -> bool:
        return self.mode == ALL or (self.mode == LIST and user_id in self.ids)

    def filter(self, notifications: list[dict]) -> list[dict]:
        return [n for n in notifications if self.allows(n.get("user_id"))]

    def address(self, notice: dict) -> list[dict]:
        """全員共通の通知に宛先を付ける。全員のときだけ broadcast を使い、
        許可リストのときは利用者ごとに user_id を指定する(許可外に届かないように)。"""
        if self.mode == ALL:
            return [dict(notice, broadcast=True)]
        if self.mode == LIST:
            return [dict(notice, user_id=uid) for uid in sorted(self.ids)]
        return []
