"""游戏掉落游标轮询（官方前端同款做法）。

``GET /wallet/ledger?gameDrops=1&afterId=<cursor>``
- 首次调用不带 afterId，用返回中最大 row.id 作初始游标（不回填历史）
- 之后凡 row.id > cursor 且 createdAtMs 在近 60 秒内 → 记为新增入账
- 游标单调递增并持久化（``kv['game_drop_cursor']``），重启不重复、不漏号
"""
import time

__all__ = ["poll_drops"]

# 轮询间隔就是 60 秒，而掉落行进钱包流水还会滞后（createdAtMs 到可见可能过一分钟）；
# 窗口若等于间隔，新行常因 age > 60s 被当历史丢掉（实测 12-27~12-30 漏 23 笔 3,064 银元）。
_FRESH_WINDOW_MS = 600_000


def poll_drops(client, store) -> list[dict]:
    """按游标增量拉游戏掉落，返回本次新增行。"""
    cursor = store.kv_get("game_drop_cursor")
    path = "/api/portal/wallet/ledger?gameDrops=1"
    if cursor:
        path += f"&afterId={cursor}"
    data = client.request("GET", path)
    rows = (data.get("ledger") or {}).get("rows") or []
    if not rows:
        return []

    max_id = max(int(row["id"]) for row in rows)
    if cursor is None:
        # 首次：只建游标，历史掉落不算我们的
        store.kv_set("game_drop_cursor", str(max_id))
        store.log_action("gamedrops", "SKIPPED", f"cursor_init={max_id}")
        return []

    current = int(cursor)
    now_ms = int(time.time() * 1000)
    new_drops = []
    for row in rows:
        row_id = int(row["id"])
        if row_id > current and now_ms - int(row["createdAtMs"]) <= _FRESH_WINDOW_MS:
            if store.add_ledger_row(row_id, "gameDrop", int(row["amount"]),
                                    int(row["createdAtMs"])):
                new_drops.append(row)
    if max_id > current:
        store.kv_set("game_drop_cursor", str(max_id))
    if new_drops:
        store.kv_set("last_drop_ms",
                     str(max(int(row["createdAtMs"]) for row in new_drops)))
        store.log_action("gamedrops", "SUCCESS",
                         f"+{sum(int(row['amount']) for row in new_drops)} "
                         f"({len(new_drops)} rows)")
    return new_drops
