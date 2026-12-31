"""幸运转盘快照：奖品池、免费次数与最近中奖记录。

服务端 ``/api/portal/lucky`` 的 ``recent`` 行里带 ``requestKey``（幂等键，
可用于重放），落库前必须剔除，只保留展示需要的字段。
"""
import json
import time
from datetime import datetime, timedelta, timezone

__all__ = ["snapshot_from", "refresh", "cached", "spins_on_day"]

TZ = timezone(timedelta(hours=8))
# 同一笔抽奖在 recent 与 ledger 的 createdAtMs 相差 5–7ms（实测），此窗口内视为同一次
_SPIN_MERGE_MS = 2000

# 只保留这些字段：requestKey / animation 一律不落库
RECENT_FIELDS = ("spinCount", "freeSpinCount", "costAmount", "silverGain",
                 "createdAtMs", "summary")


def snapshot_from(data: dict) -> dict:
    """把上游 lucky 响应整理成可安全落库/展示的快照。"""
    raw = (data or {}).get("lucky") or {}
    recent = []
    for item in (raw.get("recent") or [])[:5]:
        recent.append({key: item.get(key) for key in RECENT_FIELDS})
    return {
        "freeSpins": raw.get("freeSpins"),
        "costPerSpin": raw.get("costPerSpin"),
        "maxSpins": raw.get("maxSpins"),
        "balance": raw.get("balance"),
        "prizes": raw.get("prizes") or [],
        "recent": recent,
        "fetched_at_ms": int(time.time() * 1000),
    }


def refresh(client, store) -> dict:
    """拉一次奖品池并写入 kv（供详情页与 API 使用）。"""
    data = client.request("GET", "/api/portal/lucky")
    snap = snapshot_from(data)
    store.kv_set("lucky_snapshot", json.dumps(snap, ensure_ascii=False))
    return snap


def cached(store) -> dict:
    """读缓存的奖品池快照，坏数据当空字典。"""
    raw = store.kv_get("lucky_snapshot")
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def day_bounds(day: str) -> tuple[int, int]:
    """给 YYYY-MM-DD（北京时间）返回 [当日起点, 次日原点) 的毫秒区间。"""
    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=TZ)
    return (int(start.timestamp() * 1000),
            int((start + timedelta(days=1)).timestamp() * 1000))


def spins_on_day(store, day: str, snap: dict | None = None) -> int:
    """按日期归属统计当日转盘抽奖次数（recent 与 ledger 合并去重）。

    旧口径用 ``max(len(recent 中 >= 今日0点的行), ledger 今日 lucky_spin_gain 行数)``：
    两个来源的时间边界与刷新时刻不同（recent 只留 5 行、20 分钟刷新；ledger 5 分钟同步），
    跨 0 点时会出现「今日已抽」与「今日收益/奖品」不一致、或把次日时间戳算进今天。
    现在两个来源都严格按 ``[day 00:00, 次日 00:00)`` 归属，再按时间+金额去重同一笔抽奖。
    """
    start_ms, end_ms = day_bounds(day)
    if snap is None:
        snap = cached(store)
    events: list[tuple[int, int]] = []
    for item in (snap.get("recent") or []):
        if not isinstance(item, dict):
            continue
        try:
            ms = int(item.get("createdAtMs") or 0)
            amount = int(item.get("silverGain") or 0)
        except (TypeError, ValueError):
            continue
        if start_ms <= ms < end_ms:
            events.append((ms, amount))
    if store is not None:
        for row in store.ledger_between(start_ms, end_ms):
            if row.get("kind") != "lucky_spin_gain":
                continue
            events.append((int(row["created_at_ms"]), int(row["amount"] or 0)))
    events.sort()
    merged: list[tuple[int, int]] = []
    for ms, amount in events:
        if (merged and abs(ms - merged[-1][0]) <= _SPIN_MERGE_MS
                and amount == merged[-1][1]):
            continue
        merged.append((ms, amount))
    return len(merged)
