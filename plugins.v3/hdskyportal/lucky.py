"""幸运转盘快照：奖品池、免费次数与最近中奖记录。

服务端 ``/api/portal/lucky`` 的 ``recent`` 行里带 ``requestKey``（幂等键，
可用于重放），落库前必须剔除，只保留展示需要的字段。
"""
import json
import time

__all__ = ["snapshot_from", "refresh", "cached"]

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
