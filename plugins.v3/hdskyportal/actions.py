"""原子动作：签到、免费抽奖、呲呲呲、红包、养马。

每个动作先查本地幂等状态，再经 PortalClient 发请求，最后落 action_log。
所有写操作都带 ``requestKey``（服务端幂等去重）。
"""
import json
import random
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from .errors import AUTH_EXPIRED, PortalError

__all__ = [
    "TZ", "checkin", "checkin_target_minute", "checkin_due", "run_checkin",
    "spin_free", "claim_cici", "claim_redpackets", "horse_daily",
    "say", "chat_daily", "window_key", "window_segments",
]

TZ = ZoneInfo("Asia/Shanghai")

_WALK_INTERVAL_MS = 3 * 3600 * 1000  # 遛马最小间隔 3 小时
_FEED_DAILY_LIMIT = 2  # 喂马每天 2 次
_CHECKIN_START_HOUR = 7


def _today(now: datetime | None = None) -> str:
    """返回上海时区的当天日期串。"""
    return (now or datetime.now(TZ)).astimezone(TZ).strftime("%Y-%m-%d")


def _request_key() -> str:
    """生成幂等请求键。"""
    return uuid.uuid4().hex


def checkin_target_minute(store, day: str) -> int:
    """当天随机签到分钟（0–59），首次抽到后持久化，全天不漂移。"""
    key = f"checkin_target:{day}"
    value = store.kv_get(key)
    if value is None:
        value = str(random.randint(0, 59))
        store.kv_set(key, value)
    return int(value)


def checkin_due(store, now: datetime | None = None) -> bool:
    """判断此刻是否该签到：07:00 起、未签到、当天未尝试、已过目标分钟。"""
    local = (now or datetime.now(TZ)).astimezone(TZ)
    day = local.strftime("%Y-%m-%d")
    if local.hour < _CHECKIN_START_HOUR:
        return False
    if store.kv_get("checkin_date") == day:
        return False
    if store.kv_get("checkin:attempted_date") == day:
        return False
    target = checkin_target_minute(store, day)
    if local.hour == _CHECKIN_START_HOUR and local.minute < target:
        return False
    return True


def run_checkin(client, store, now: datetime | None = None, retries: int = 3,
                retry_delay: float = 10, sleeper=None) -> str:
    """定时任务入口：先判窗口，再写 attempted，最后执行签到。

    先写 ``checkin:attempted_date`` 是为了防止 7 点 cron 与启动补跑并发重复签。
    """
    local = (now or datetime.now(TZ)).astimezone(TZ)
    if not checkin_due(store, local):
        return "NOT_DUE"
    store.kv_set("checkin:attempted_date", local.strftime("%Y-%m-%d"))
    return checkin(client, store, retries=retries, retry_delay=retry_delay,
                   sleeper=sleeper, now=local)


def checkin(client, store, retries: int = 3, retry_delay: float = 10,
            sleeper=None, now: datetime | None = None) -> str:
    """每日签到：先读服务端权威状态，失败按 10 秒间隔重试 3 次。

    重试只针对网络/服务端错误；``AUTH_EXPIRED`` 立即冒泡，避免用坏 cookie 空转。
    """
    today = _today(now)
    if store.kv_get("checkin_date") == today:
        return "ALREADY"
    sleep = sleeper or time.sleep
    last_error: PortalError | None = None
    for attempt in range(retries + 1):
        try:
            return _checkin_once(client, store, today)
        except PortalError as exc:
            if exc.code == AUTH_EXPIRED:
                raise
            last_error = exc
            if attempt < retries:
                sleep(retry_delay)
    if last_error:
        last_error.message = f"{last_error.message} (attempt {retries + 1})"
        raise last_error
    return "FAILED"


def _checkin_once(client, store, today: str) -> str:
    """签到一次：先看服务端是否已签，再 POST 签到。"""
    session = client.request("GET", "/api/portal/session")
    daily = (session.get("profile") or {}).get("dailyCheckin") or {}
    server_date = str(daily.get("date") or today)
    if daily.get("checkedIn"):
        store.kv_set("checkin_date", server_date)
        store.log_action("checkin", "DONE", f"already server {server_date}")
        return "ALREADY"
    try:
        data = client.request(
            "POST", "/api/portal/daily-checkin", json={"requestKey": _request_key()})
    except PortalError as exc:
        if "已签到" in exc.message:
            store.kv_set("checkin_date", server_date)
            store.log_action("checkin", "DONE", f"already: {exc.message}")
            return "ALREADY"
        raise
    store.kv_set("checkin_date", server_date)
    store.log_action("checkin", "SUCCESS", str(data.get("amount", "")))
    return "SUCCESS"


def spin_free(client, store, max_spins: int = 5) -> dict:
    """免费抽奖：次数以服务端 ``lucky.freeSpins`` 为准，为 0 则不发请求。"""
    from .lucky import refresh, snapshot_from

    data = client.request("GET", "/api/portal/lucky")
    store.kv_set("lucky_snapshot", json.dumps(snapshot_from(data), ensure_ascii=False))
    free = int((data.get("lucky") or {}).get("freeSpins") or 0)
    spun = 0
    gained = 0
    for _ in range(min(free, max_spins)):
        try:
            res = client.request(
                "POST", "/api/portal/lucky/spin", json={"requestKey": _request_key()})
        except PortalError as exc:
            if exc.code == AUTH_EXPIRED:
                raise
            # 「次数超出范围」等视为额度用尽，停手等次日
            store.log_action("spin", "FAILED", f"{exc.code}: {exc.message}")
            break
        spun += 1
        gained += int((res.get("result") or {}).get("silverGain") or 0)
    if spun:
        store.log_action("spin", "SUCCESS", f"+{gained} spun={spun}")
        # 抽完刷新一次：最近中奖记录与免费次数立刻反映到详情页
        try:
            refresh(client, store)
        except PortalError:
            pass
    else:
        store.log_action("spin", "DONE", f"freeSpins={free}")
    return {"spun": spun, "gained": gained}


def claim_cici(client, store, notifier=None) -> dict:
    """呲呲呲掉落：未领取按钮逐个领取，``processing`` 时本轮停手不重试。"""
    data = client.request("GET", "/api/portal/secretary/activities")
    cici = data.get("cici")
    if not cici:
        store.log_action("cici", "DONE", "no_round")
        return {"claimed": [], "skipped": 0}

    buttons = cici.get("buttons") or []
    unclaimed = [button for button in buttons if not button.get("claimed")]
    my_count = int(cici.get("myClaimCount") or 0)
    limit = int(cici.get("claimLimit") or 0)
    # 服务端字段原样记录（不归一化、不改写），用于判定「轮次间隙占位 / 异常态」
    store.log_action("cici", "PROBE", json.dumps({
        "canClaim": cici.get("canClaim"),
        "disabledReason": cici.get("disabledReason"),
        "myClaimCount": cici.get("myClaimCount"),
        "claimLimit": cici.get("claimLimit"),
        "remainingCount": cici.get("remainingCount"),
        "totalCount": cici.get("totalCount"),
        "roundId": str(cici.get("roundId") or "")[:8],
        "buttonsTotal": len(buttons),
        "buttonsClaimed": len(buttons) - len(unclaimed),
    }, ensure_ascii=False))
    if not cici.get("canClaim", True) or (limit and my_count >= limit):
        reason = cici.get("disabledReason") or f"limit {my_count}/{limit}"
        store.log_action("cici", "DONE", reason)
        return {"claimed": [], "skipped": len(unclaimed)}

    claimed: list = []
    gained = 0
    for button in unclaimed:
        if limit and my_count + len(claimed) >= limit:
            break
        res = client.request(
            "POST", "/api/portal/secretary/cici/claim",
            json={"roundId": cici["roundId"], "buttonId": button["id"],
                  "requestKey": _request_key()})
        if res.get("code") == "processing":
            # 服务端去重中：停本轮，告警，绝不重试
            if notifier:
                notifier(title="HDSky cici 领取返回 processing",
                         text="本轮已停手，等待下一轮。")
            store.log_action("cici", "DONE", "processing")
            break
        claimed.append(button["id"])
        gained += int(res.get("silverGain") or 0)
    if claimed:
        store.log_action("cici", "SUCCESS", f"+{gained} ids={claimed}")
    return {"claimed": claimed, "skipped": len(unclaimed) - len(claimed)}


def claim_redpackets(client, store) -> dict:
    """红包抢领：``canClaim`` 且未过期才抢。"""
    data = client.request("GET", "/api/portal/red-packets")
    packets = data.get("packets") or []
    now_ms = int(data.get("serverTimeMs") or time.time() * 1000)
    claimed: list = []
    gained = 0
    skipped = 0
    for packet in packets:
        if not packet.get("canClaim"):
            skipped += 1
            continue
        if packet.get("expiresAtMs") and packet["expiresAtMs"] <= now_ms:
            skipped += 1
            continue
        res = client.request(
            "POST", "/api/portal/red-packets/claim",
            json={"id": packet["id"], "requestKey": _request_key()})
        claimed.append(packet["id"])
        gained += int(res.get("amount") or 0)
    if claimed:
        store.log_action("redpacket", "SUCCESS", f"+{gained} ids={claimed}")
    else:
        store.log_action("redpacket", "DONE", f"nothing claimable (skipped={skipped})")
    return {"claimed": claimed, "skipped": skipped}


def _write_horse_snapshot(store, horse: dict, profile: dict, state: dict,
                          stats: dict) -> None:
    """把养马状态写进 kv，供详情页展示（每次例行任务顺手刷新）。"""
    training = profile.get("training") or horse.get("training") or {}
    feeds = horse.get("feeds") or []
    store.kv_set("horse_snapshot", json.dumps({
        "name": profile.get("horse_name"),
        "level": profile.get("level"),
        "exp": profile.get("exp"),
        "stamina": profile.get("stamina"),
        "mood": profile.get("mood"),
        "satiety": profile.get("satiety"),
        "status": profile.get("status"),
        "stateLabel": state.get("label") or state.get("detail"),
        "canWalk": state.get("canWalk"),
        "canFeed": state.get("canFeed"),
        "trainingPoints": training.get("points"),
        "trainingFull": training.get("fullPoints"),
        "trainingPercent": training.get("percent"),
        "walkToday": stats.get("walkCountToday"),
        "walkMax": stats.get("walkMax"),
        "feedToday": stats.get("feedCountToday"),
        "feedMax": stats.get("feedMax"),
        "lastWalkMs": profile.get("last_walk_at_ms"),
        "cheapestFeed": min(feeds, key=lambda f: f.get("amount", 1 << 62)).get("label")
                        if feeds else None,
        "cheapestFeedCost": min(feeds, key=lambda f: f.get("amount", 1 << 62)).get("amount")
                            if feeds else None,
        "at_ms": int(time.time() * 1000),
    }, ensure_ascii=False))


def horse_daily(client, store, notifier=None, now=None) -> dict:
    """养马日常：遛马（3 小时间隔）+ 喂马（每天 2 次，取最便宜饲料）。

    未认养不自动认养、马死了不自动复活——这两件事要花银元，留给人决定。
    """
    now_ms = int(now.timestamp() * 1000) if isinstance(now, datetime) else int(
        now if isinstance(now, (int, float)) else time.time() * 1000)
    data = client.request("GET", "/api/portal/horse")
    horse = data.get("horse") or {}
    profile = horse.get("profile")
    if not profile:
        store.log_action("horse", "SKIPPED", "no_horse")
        return {"walked": False, "fed": False, "reason": "no_horse"}

    state = profile.get("state") or {}
    stats = horse.get("stats") or {}
    _write_horse_snapshot(store, horse, profile, state, stats)
    if state.get("isDead"):
        if notifier:
            notifier(title="HDSky 马已死亡", text="请手动决定是否花银元复活。")
        store.log_action("horse", "FAILED", "dead")
        return {"walked": False, "fed": False, "reason": "dead"}

    walked = False
    fed = False
    gained = 0
    walk_count = int(stats.get("walkCountToday") or 0)
    walk_max = int(stats.get("walkMax") or 0)
    last_walk = int(store.kv_get("horse_last_walk_ms") or 0)
    if (state.get("canWalk", True) and walk_count < walk_max
            and now_ms - last_walk >= _WALK_INTERVAL_MS):
        res = client.request(
            "POST", "/api/portal/horse/action",
            json={"action": "walk", "requestKey": _request_key()})
        walked = True
        store.kv_set("horse_last_walk_ms", str(now_ms))
        result = res.get("result") or {}
        gained += int(result.get("silverGain") or result.get("reward")
                      or result.get("amount") or 0)

    feed_count = int(stats.get("feedCountToday") or 0)
    if state.get("canFeed", True) and feed_count < _FEED_DAILY_LIMIT:
        feeds = horse.get("feeds") or []
        if feeds:
            cheapest = min(feeds, key=lambda feed: feed.get("amount", 1 << 62))
            client.request(
                "POST", "/api/portal/horse/action",
                json={"action": "feed", "feedType": cheapest["key"],
                      "requestKey": _request_key()})
            fed = True
            gained -= int(cheapest.get("amount") or 0)  # 喂马是支出

    # 赛马官赛（免费，每天一次，00:01–19:59 报名、20:00 开奖）：不需要 HDSky UID
    official_joined = False
    official_note = ""
    official = (horse.get("competitions") or {}).get("official") or {}
    if (official.get("signupOpen") and not official.get("joined")
            and (official.get("eligibility") or {}).get("canRace", True)):
        day = _today(datetime.fromtimestamp(now_ms / 1000, TZ))
        if store.kv_get("horse_official_try_day") != day:
            try:
                client.request("POST", "/api/portal/horse/race/action",
                               json={"action": "official_join",
                                     "requestKey": _request_key()})
                official_joined = True
                store.kv_set("horse_official_try_day", day)
            except PortalError as exc:
                # 409「已经报名」是并发下的正常结果，不算失败
                if exc.status == 409 or "已经报名" in str(exc.message):
                    store.kv_set("horse_official_try_day", day)
                else:
                    official_note = f" official_join_err={str(exc.message)[:80]}"

    if walked or fed or official_joined:
        parts = []
        if walked:
            parts.append(f"walk {walk_count + 1}/{walk_max}")
        if fed:
            parts.append("feed")
        if official_joined:
            parts.append("official_join")
        detail = " ".join(parts)
        if gained:
            detail += f" {'+' if gained > 0 else ''}{gained}"
        detail += official_note
        store.log_action("horse", "SUCCESS", detail)
    else:
        store.log_action(
            "horse", "DONE",
            f"walk {walk_count}/{walk_max} feed {feed_count}/{_FEED_DAILY_LIMIT}"
            f"{official_note}")
    return {"walked": walked, "fed": fed, "official_joined": official_joined,
            "reason": "ok"}


_SENT_INTERVAL_MS = 15_000   # 窗口内 15 秒一句
_SENT_JITTER_MS = 5_000      # ±5s 抖动：机械固定间隔是和真人最大的区别
PEAK_START_HOUR = 19         # 19–24 点服务端额度 3 次/时 → 3 个 20 分钟窗口


def _local_dt(now_ms: int) -> datetime:
    """毫秒时间戳 → 上海本地时间。"""
    return datetime.fromtimestamp(now_ms / 1000, TZ)


def window_segments(hour: int) -> list[tuple[int, int]]:
    """某小时的窗口划分：普通 2 个半小时段、峰值 3 个 20 分钟段。

    每段返回起点允许区间（起点别太靠段尾，留足发送时间）。
    """
    if hour >= PEAK_START_HOUR:
        return [(0, 10), (20, 30), (40, 50)]
    return [(0, 20), (30, 50)]


def _segment_index(moment: datetime) -> int:
    """当前时刻落在第几个窗口段。"""
    if moment.hour >= PEAK_START_HOUR:
        return 0 if moment.minute < 20 else (1 if moment.minute < 40 else 2)
    return 0 if moment.minute < 30 else 1


def window_key(now_ms: int) -> str:
    """窗口 key：YYYYMMDDHH + 段号（普通 0/1，峰值 0/1/2）。"""
    moment = _local_dt(now_ms)
    return moment.strftime("%Y%m%d%H") + str(_segment_index(moment))


def _window_start_minute(store, now_ms: int) -> int:
    """每个窗口随机抽一次起点并持久化（同窗口不漂移）。"""
    moment = _local_dt(now_ms)
    index = _segment_index(moment)
    key = f"chat:window_start:{window_key(now_ms)}"
    low, high = window_segments(moment.hour)[index]
    value = store.kv_get(key)
    if value is None or not (low <= int(value) <= high):
        # 无值，或旧模型遗留的起点不在当前模型允许区间内 → 重抽
        value = str(random.randint(low, high))
        store.kv_set(key, value)
    return int(value)


def say(client, store, text: str) -> dict:
    """发一句聊天。掉落同步判定：响应体 ``randomDrop.amount`` 即结果。"""
    res = client.request(
        "POST", "/api/portal/chat/messages",
        json={"text": text, "requestKey": _request_key()})
    amount = int((res.get("randomDrop") or {}).get("amount") or 0)
    return {"hit": amount > 0, "amount": amount}


def chat_daily(client, store, pool, now_ms: int | None = None) -> dict:
    """聊天掉落：半小时窗口、窗口内 15s±5s 一句。

    短路顺序（前三条零 HTTP）：
    1) 本小时额度为 0（停止键）→ 2) 本窗口已命中 → 3) 未到窗口起点
    4) 距上一句不足抖动间隔 → 5) 查 session，聊天额度为 0 写停止键
    6) 发一句；命中写 window_hit 结束本窗口
    """
    from .quota import parse_remaining_drops

    now_ms = now_ms or int(time.time() * 1000)
    key = window_key(now_ms)
    moment = _local_dt(now_ms)
    quota_key = f"chat:no_quota:{moment.strftime('%Y%m%d%H')}"

    if store.kv_get(quota_key):
        return {"sent": False, "hit": False, "amount": 0, "reason": "no_quota"}
    if store.kv_get(f"chat:window_hit:{key}"):
        return {"sent": False, "hit": False, "amount": 0, "reason": "window_hit"}

    start_min = _window_start_minute(store, now_ms)
    start_ms = int(moment.replace(minute=start_min, second=0, microsecond=0).timestamp() * 1000)
    if now_ms < start_ms:
        return {"sent": False, "hit": False, "amount": 0, "reason": "outside_window"}

    last = int(store.kv_get("chat:last_sent_ms") or 0)
    interval = _SENT_INTERVAL_MS + random.randint(-_SENT_JITTER_MS, _SENT_JITTER_MS)
    if last and now_ms - last < interval:
        return {"sent": False, "hit": False, "amount": 0, "reason": "pacing"}

    session = client.request("GET", "/api/portal/session")
    today = ((session.get("profile") or {}).get("todayInfo") or {})
    # 2026-12 起服务端把「聊天 / 游戏」掉落合并成共享额度池：
    # 优先读 randomDropQuota.remaining（同一小时里游戏掉落也会消耗它），
    # 老格式「聊天 N · 游戏 M」只作兜底；解析不出来就停手，绝不猜 0。
    remaining = (today.get("randomDropQuota") or {}).get("remaining")
    if remaining is None:
        remaining, _ = parse_remaining_drops(str(today.get("remainingDrops") or ""))
    try:
        remaining = int(remaining)
    except (TypeError, ValueError):
        remaining = None
    if remaining is None:
        store.kv_set(quota_key, "1")
        store.log_action("chat", "FAILED",
                         f"invalid remainingDrops={today.get('remainingDrops')!r}")
        return {"sent": False, "hit": False, "amount": 0, "reason": "invalid_quota"}
    if remaining <= 0:
        store.kv_set(quota_key, "1")
        logged_key = f"chat:no_quota_logged:{key}"
        if store.kv_get(logged_key) != "1":
            store.log_action("chat", "DONE", "no_quota")
            store.kv_set(logged_key, "1")
        return {"sent": False, "hit": False, "amount": 0, "reason": "no_quota"}

    store.kv_set("chat:last_sent_ms", str(now_ms))
    try:
        text = pool.next(now_ms)
    except RuntimeError:
        store.log_action("chat", "DONE", "no_phrase")
        return {"sent": False, "hit": False, "amount": 0, "reason": "no_phrase"}
    res = say(client, store, text)
    if res["hit"]:
        store.kv_set(f"chat:window_hit:{key}", "1")
        store.kv_set("last_drop_ms", str(now_ms))
        store.log_action("chat", "SUCCESS", f"+{res['amount']} | {text}")
        return {"sent": True, "hit": True, "amount": res["amount"], "reason": "hit"}
    store.log_action("chat", "MISS", text)
    return {"sent": True, "hit": False, "amount": 0, "reason": "miss"}
