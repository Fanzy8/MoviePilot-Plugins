"""额度快照：以服务端返回为准，本地只缓存展示。

2026-12 起服务端把「聊天 / 游戏」掉落合并成一个共享额度池，返回两处证据：
- ``todayInfo.remainingDrops`` = ``"聊天 4 · 游戏 4（共享）"``（两个数字恒等，只是兼容旧客户端）
- ``todayInfo.randomDropQuota`` = ``{limit, used, remaining, boost, startsAtMs, resetsAtMs}``

以 ``randomDropQuota`` 为准（能直接拿到上限/已用/重置时间）；字符串只作兜底，
解析不出来时返回 ``(None, None)``，由调用方决定停止键，绝不猜成 0。
"""
import json
import re
import time

__all__ = ["parse_remaining_drops", "parse_drop_quota", "snapshot"]

_DROPS_RE = re.compile(r"聊天\s*(\d+)\s*·\s*游戏\s*(\d+)")


def parse_remaining_drops(text: str) -> tuple[int | None, int | None]:
    """解析「聊天 N · 游戏 M」（含「（共享）」后缀）；无法解析返回 (None, None)。"""
    match = _DROPS_RE.search(text or "")
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2))


def parse_drop_quota(today: dict) -> dict | None:
    """解析合并后的每小时掉落额度；字段缺失或非法时返回 None。"""
    raw = (today or {}).get("randomDropQuota")
    if not isinstance(raw, dict):
        return None
    try:
        limit = int(raw.get("limit"))
        remaining = int(raw.get("remaining"))
    except (TypeError, ValueError):
        return None
    used = raw.get("used")
    try:
        used = int(used) if used is not None else max(0, limit - remaining)
    except (TypeError, ValueError):
        used = max(0, limit - remaining)
    return {
        "limit": limit,
        "used": used,
        "remaining": remaining,
        "boost": bool(raw.get("boost")),
        "starts_at_ms": raw.get("startsAtMs"),
        "resets_at_ms": raw.get("resetsAtMs"),
    }


def snapshot(client, store) -> dict:
    """拉一次 session 并把额度快照写进 kv，供页面/API 展示。"""
    data = client.request("GET", "/api/portal/session")
    profile = data.get("profile") or {}
    wallet = profile.get("wallet") or {}
    today = profile.get("todayInfo") or {}
    checkin = profile.get("dailyCheckin") or {}
    remaining_text = str(today.get("remainingDrops") or "")
    drops_chat, drops_game = parse_remaining_drops(remaining_text)
    drop_quota = parse_drop_quota(today)
    if drop_quota is not None:
        # 共享池：聊天/游戏的「本小时剩余」是同一个数
        drops_chat = drops_game = drop_quota["remaining"]
    snap = {
        "balance": wallet.get("balance"),
        "drops_chat": drops_chat,
        "drops_game": drops_game,
        # 「聊天 N · 游戏 M（共享）」= 合并口径；老版本只有两个独立数字
        "drops_shared": ("共享" in remaining_text) or (drop_quota is not None),
        "drop_quota": drop_quota,
        "free_spins": today.get("freeSpins"),
        "free_spin_limit": today.get("freeSpinLimit"),
        "random_drop_total": today.get("randomDropTotal"),
        "random_drop_threshold": today.get("randomDropThreshold"),
        "checked_in": checkin.get("checkedIn"),
        # 门户权威今日收支与签到奖励：详情页「今日汇总」「签到」板块用，
        # 本地流水有分钟级滞后，标题数字以服务端为准
        "today_income": today.get("income"),
        "today_expense": today.get("expense"),
        "today_net": today.get("net"),
        "checkin_amount": checkin.get("amount"),
        "at_ms": int(time.time() * 1000),
    }
    store.kv_set("quota_snapshot", json.dumps(snap, ensure_ascii=False))
    return snap
