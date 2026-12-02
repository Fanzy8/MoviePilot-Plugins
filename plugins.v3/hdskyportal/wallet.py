"""银元流水：增量入库 + 明细/统计（服务端字段原样存，不造类别名）。

行结构：``{id, type, label, amount, status, createdAtMs}``
- kind = 服务端 type，label = 服务端 label，amount 已带符号直接用。
- 首次调用把返回的全部行入库（明细要完整），之后按 id 游标增量拉。
"""
from datetime import datetime, timedelta, timezone

__all__ = ["poll_ledger", "ledger_page", "stats", "daily_series"]

TZ = timezone(timedelta(hours=8))
LEDGER_PATH = "/api/portal/wallet/ledger"


def poll_ledger(client, store) -> int:
    """增量拉取全部流水，返回新入库行数。"""
    cursor = store.kv_get("ledger_cursor")
    path = LEDGER_PATH + (f"?afterId={cursor}" if cursor else "")
    data = client.request("GET", path)
    rows = (data.get("ledger") or {}).get("rows") or []
    inserted = 0
    max_id = int(cursor) if cursor else 0
    for row in rows:
        row_id = int(row["id"])
        if store.add_ledger_row(
            row_id, str(row.get("type") or ""), int(row.get("amount") or 0),
            int(row["createdAtMs"]), label=str(row.get("label") or ""), source="portal",
        ):
            inserted += 1
        max_id = max(max_id, row_id)
    if rows and str(max_id) != (cursor or ""):
        store.kv_set("ledger_cursor", str(max_id))
    if inserted:
        store.log_action("ledger", "SUCCESS", f"+{inserted} rows")
    return inserted


def ledger_page(store, limit: int = 200, offset: int = 0) -> dict:
    """分页取流水明细与总数。"""
    return {"rows": store.ledger_page(limit, offset), "total": store.ledger_count()}


def stats(store, day: str) -> dict:
    """按天统计收入/支出/净额、分时曲线与类型汇总。"""
    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=TZ)
    end = start + timedelta(days=1)
    rows = store.ledger_between(int(start.timestamp() * 1000), int(end.timestamp() * 1000))

    income = sum(row["amount"] for row in rows if row["amount"] > 0)
    expense = -sum(row["amount"] for row in rows if row["amount"] < 0)
    by_hour = [{"hour": hour, "income": 0, "expense": 0} for hour in range(24)]
    for row in rows:
        hour = datetime.fromtimestamp(row["created_at_ms"] / 1000, TZ).hour
        if row["amount"] > 0:
            by_hour[hour]["income"] += row["amount"]
        else:
            by_hour[hour]["expense"] += -row["amount"]

    kinds: dict[str, dict] = {}
    tenhalf = {"wins": 0, "losses": 0, "net": 0}
    for row in rows:
        item = kinds.setdefault(row["kind"], {"kind": row["kind"],
                                              "label": row["label"] or row["kind"],
                                              "count": 0, "amount": 0})
        item["count"] += 1
        item["amount"] += row["amount"]
        if row["kind"] == "tenhalf_settlement":
            # 顺手算十点半胜负：调用方不必再扫一遍当日流水
            tenhalf["net"] += row["amount"]
            if row["amount"] > 0:
                tenhalf["wins"] += 1
            elif row["amount"] < 0:
                tenhalf["losses"] += 1

    return {
        "day": {"income": income, "expense": expense, "net": income - expense},
        "by_hour": by_hour,
        "by_kind": sorted(kinds.values(), key=lambda item: -abs(item["amount"])),
        "tenhalf": tenhalf,
    }


def daily_series(store, days: int = 60) -> list[dict]:
    """按天汇总最近 N 天（含今天）的收支，供历史收益日历用。

    没有流水的那天也返回（金额为 0），前端画格子时不会缺位。
    """
    days = max(1, min(int(days or 60), 366))
    today = datetime.now(TZ).date()
    start = today - timedelta(days=days - 1)
    start_ms = int(datetime.combine(start, datetime.min.time(), tzinfo=TZ).timestamp() * 1000)
    end_ms = int(datetime.combine(today + timedelta(days=1),
                                  datetime.min.time(), tzinfo=TZ).timestamp() * 1000)
    buckets: dict[str, dict] = {}
    for row in store.ledger_between(start_ms, end_ms):
        day = datetime.fromtimestamp(row["created_at_ms"] / 1000, TZ).date().isoformat()
        item = buckets.setdefault(day, {"income": 0, "expense": 0, "net": 0})
        if row["amount"] > 0:
            item["income"] += row["amount"]
        else:
            item["expense"] += -row["amount"]
        item["net"] += row["amount"]

    series = []
    cursor = start
    while cursor <= today:
        key = cursor.isoformat()
        item = buckets.get(key) or {"income": 0, "expense": 0, "net": 0}
        series.append({"day": key, **item, "has_data": key in buckets})
        cursor += timedelta(days=1)
    return series
