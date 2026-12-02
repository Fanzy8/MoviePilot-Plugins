"""观影掉落（方案 A）：复刻 Windows 客户端的本地时钟与 claim 契约。

客户端证据（HDSkyWindows.dll 0.8.1）：
- 3 小时一个 session，13 个掉落点；首个 8–15 分钟，之后约 8.4 分钟 ±4 分钟。
- ``dropId`` 每次新 GUID；``watchSessionId`` 是 session GUID；``dropIndex`` 0–12。
- 服务端只校验 itemId 非空，日上限 2,000。

本实现不做「爆发式刷满」：每次调用最多领 1 次，下一次间隔随机 8–15 分钟；
到本地/服务端日上限即停。调度器每分钟调用一次，未到时间零 HTTP。
"""
import random
import time
import uuid
from datetime import datetime

from .policy import TZ

__all__ = ["claim_watchdrop", "DAILY_CAP", "MIN_GAP_MS", "MAX_GAP_MS"]

DAILY_CAP = 2000
MAX_DROPS_PER_SESSION = 13
SESSION_MS = 3 * 3600 * 1000
MIN_GAP_MS = 8 * 60 * 1000
MAX_GAP_MS = 15 * 60 * 1000


def _local(now_ms: int) -> datetime:
    """毫秒时间戳 → 上海本地时间。"""
    return datetime.fromtimestamp(now_ms / 1000, TZ)


def _ledger_total(store, day: str) -> int:
    """从本地流水恢复当天已领金额，避免重启后重复领。"""
    start = int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=TZ).timestamp() * 1000)
    end = start + 24 * 3600 * 1000
    rows = store.ledger_between(start, end)
    return sum(int(row.get("amount") or 0) for row in rows
               if row.get("kind") == "emby_silver_drop")


def _new_session(store, now_ms: int) -> None:
    """开一个新 session：新 GUID、记录起点、掉落点归零。"""
    store.kv_set("watchdrop:session_id", uuid.uuid4().hex)
    store.kv_set("watchdrop:session_started_ms", str(now_ms))
    store.kv_set("watchdrop:index", "0")


def _init_day(store, now_ms: int) -> tuple[str, int]:
    """跨日初始化：恢复流水累计、重置 session 与下一次时间。"""
    day = _local(now_ms).strftime("%Y-%m-%d")
    if store.kv_get("watchdrop:day") != day:
        store.kv_set("watchdrop:day", day)
        store.kv_set("watchdrop:total", str(_ledger_total(store, day)))
        store.kv_set("watchdrop:next_ms", "0")
        _new_session(store, now_ms)
    if not store.kv_get("watchdrop:item_id"):
        store.kv_set("watchdrop:item_id", uuid.uuid4().hex)
    return day, int(store.kv_get("watchdrop:total") or 0)


def claim_watchdrop(client, store, now_ms: int | None = None, rng=None) -> dict:
    """领一次观影掉落；未到时间/到日上限时零 HTTP。"""
    now_ms = now_ms or int(time.time() * 1000)
    rng = rng or random.Random()
    day, total = _init_day(store, now_ms)

    if total >= DAILY_CAP:
        cap_key = f"watchdrop:cap_logged:{day}"
        if store.kv_get(cap_key) != "1":
            store.log_action("watchdrop", "DONE", f"daily_cap {total}/{DAILY_CAP}")
            store.kv_set(cap_key, "1")
        return {"claimed": False, "reason": "daily_cap", "total": total,
                "next_ms": 0, "daily_limit": True}

    next_ms = int(store.kv_get("watchdrop:next_ms") or 0)
    if next_ms and now_ms < next_ms:
        return {"claimed": False, "reason": "not_due", "total": total,
                "next_ms": next_ms, "daily_limit": False}

    session_id = store.kv_get("watchdrop:session_id")
    started = int(store.kv_get("watchdrop:session_started_ms") or 0)
    index = int(store.kv_get("watchdrop:index") or 0)
    if not session_id or now_ms - started >= SESSION_MS or index >= MAX_DROPS_PER_SESSION:
        _new_session(store, now_ms)
        session_id = store.kv_get("watchdrop:session_id")
        index = 0

    body = {
        "dropId": str(uuid.uuid4()),
        "watchSessionId": session_id,
        "dropIndex": index,
        "itemId": store.kv_get("watchdrop:item_id"),
    }
    payload = client.request("POST", "/api/portal/emby/silver-drop/claim", json=body)
    result = payload.get("result") or {}
    claimed = bool(result.get("claimed"))
    amount = int(result.get("amount") or 0)
    duplicate = bool(result.get("duplicate"))
    limit = bool(result.get("dailyLimitReached"))

    if claimed and not duplicate and amount > 0:
        total = min(DAILY_CAP, total + amount)
        store.kv_set("watchdrop:total", str(total))
    store.kv_set("watchdrop:index", str(index + 1))

    if limit or total >= DAILY_CAP:
        total = DAILY_CAP
        store.kv_set("watchdrop:total", str(total))
        store.kv_set("watchdrop:next_ms", "0")
        store.log_action("watchdrop", "DONE", f"daily_limit total={total}")
        store.kv_set(f"watchdrop:cap_logged:{day}", "1")
        return {"claimed": claimed, "amount": amount, "total": total,
                "next_ms": 0, "daily_limit": True}

    gap = rng.randint(MIN_GAP_MS, MAX_GAP_MS)
    store.kv_set("watchdrop:next_ms", str(now_ms + gap))
    if duplicate:
        store.log_action("watchdrop", "DONE", f"duplicate total={total}")
    elif claimed and amount > 0:
        store.log_action("watchdrop", "SUCCESS",
                         f"+{amount} total={total}/{DAILY_CAP} index={index}")
    else:
        store.log_action("watchdrop", "DONE", f"no_credit total={total}")
    return {"claimed": claimed, "amount": amount, "total": total,
            "next_ms": now_ms + gap, "daily_limit": False}
