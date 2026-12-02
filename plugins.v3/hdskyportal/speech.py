"""赛后一句话：把对局结果翻译成一句人话，排队后由聊天任务发出。

设计目标：像真人一样「看到结果 → 过几秒回一句」，而不是 15 秒连发。

- 玩家局 / 开庄结算时 enqueue（60%/70% 概率，5-25 秒后到期）；
- 开庄成功后 enqueue 邀约（报名窗口内发，同一桌只发一次）；
- 聊天任务每 15 秒取一条到期的发出去；
- 节流：≥90 秒一条、≤6 条/小时、≤50 条/天（第一周保守值）；
- 额度：共享掉落剩余为 0 不发；最近 3 分钟有掉落也不发（避免撞冷却）；
- 去重：同一条 7 天内不重复。

话术按结算细分：自己 5 小 / 10.5、庄家 5 小 / 10.5、同桌别人 5 小 / 10.5、
当庄被 5 小 / 被 10.5、爆牌、庄家爆牌、普通输赢、开庄邀约。
"""
import json
import random
import time
from datetime import datetime

from .policy import TZ

__all__ = [
    "enqueue_player", "enqueue_dealer", "enqueue_invite", "tick",
    "manual_say", "category_of_player", "category_of_dealer",
]

# ---- 节奏参数（第一周保守值，可直接改这里） ----
SPEAK_PROB = 0.6             # 普通局面说话概率
INVITE_PROB = 0.7            # 开庄邀约概率
DELAY_MS = (5_000, 15_000)   # 结算后 5-15 秒发（下一局来得快，别拖太久）
INVITE_DELAY_MS = (5_000, 20_000)
MIN_GAP_MS = 75_000          # 两条之间至少 75 秒
MAX_PER_HOUR = 6             # 每小时最多 6 条消息
MAX_PER_DAY = 50             # 每天最多 50 条消息
DROP_COOLDOWN_MS = 180_000   # 最近 3 分钟有掉落就不发
DEDUP_MS = 7 * 24 * 3600 * 1000
STALE_MS = 120_000           # 排队超过 2 分钟的句子作废
SHORT_PROB = 0.2             # 普通局面 20% 概率用短句

LINES = {
    # ---- 特殊牌型：自己 ----
    "five_small": [
        "五小！", "五小起飞", "难得五小", "终于凑齐五小", "五小吃满",
        "五小，舒服", "运气爆棚", "五小！这波爽",
    ],
    "ten_half": [
        "十点半！", "难得十点半", "10.5，收工", "十点半，舒服", "终于来把十点半",
    ],
    # ---- 特殊牌型：庄家（我们是玩家，庄家 5 小 / 10.5） ----
    "dealer_five_small": [
        "庄家五小，赔麻了", "五小赔五倍，血亏", "庄家五小，服了", "一把五小回到解放前",
    ],
    "dealer_ten_half": [
        "庄家十点半，赔双倍", "十点半，难受", "这庄没法做了", "被十点半了",
    ],
    # ---- 特殊牌型：同桌别人 ----
    "other_five_small": [
        "有人五小", "五小，牛啊", "这手气可以", "沾沾喜气", "五小，羡慕",
    ],
    "other_ten_half": [
        "有人十点半", "十点半，稳", "这运气可以啊", "羡慕十点半",
    ],
    # ---- 当庄：被玩家 5 小 / 10.5 ----
    "dealer_paid_five_small": [
        "有人五小，赔麻了", "五小赔五倍，血亏", "这庄做得心痛", "一把五小回到解放前",
        "五小，顶不住",
    ],
    "dealer_paid_ten_half": [
        "被十点半了", "十点半，赔双倍", "这庄没法做了", "十点半，难受",
    ],
    # ---- 普通结果 ----
    "win": [
        "今天手气可以", "这把手气不错", "小赚一点", "运气来了", "见好就收",
        "还好没贪", "险胜险胜", "多谢老板", "这波不亏", "手气回来了",
        "难得赢一把", "今天状态在线", "美滋滋", "舒服了", "赚点零花", "这把稳",
    ],
    "lose": [
        "这把有点背", "手气太差", "今天不适合玩这个", "再来一把", "不玩了不玩了",
        "心态有点崩", "又是差一点", "输麻了", "这牌没法看", "今天白干",
        "下次一定", "唉，又是这样", "不该跟的", "手气冰凉", "又给庄家送钱",
    ],
    "bust": [
        "贪了贪了", "这牌要不得", "不该要的", "手贱", "爆得明明白白",
        "多要一张就爆", "差一点就停住", "爆成渣了",
    ],
    "dealer_bust": [
        "庄家爆了", "哈哈庄家爆了", "这庄家有点背", "庄家今天不行", "庄家送温暖",
    ],
    "other_bust": [
        "对面爆了", "哈哈对面爆了", "对面也爆了",
    ],
    # ---- 当庄 ----
    "dealer_win": [
        "承让承让", "这桌收了", "今天庄家手气不错", "收工", "舒服",
    ],
    "dealer_lose": [
        "今天庄家手气不行", "又赔了", "庄家难做", "坐庄不易", "这庄没法做了",
    ],
    "dealer_invite": [
        "老铁们来一把", "铁子来玩啊", "有人来吗", "缺人，来吗", "老铁来玩",
        "铁子们上啊", "等老铁来", "来几个老铁", "老铁们继续", "铁子，来一把",
        "兄弟们来玩", "来人啊", "坐等老铁", "老铁们，来玩两把", "bro 来一把",
        "来啊 bro", "继续玩啊", "还有人来吗",
    ],
    "dealer_invite_one_seat": [
        "还差一个，来吗", "就差一个，老铁快来", "最后一个位，来不来",
    ],
    "dealer_invite_few_seats": [
        "还差几个，来人", "还差两三个，来玩", "再来几个老铁",
    ],
    # ---- 短句 / 通用 ----
    "short": [
        "爆了", "又爆了", "麻了", "服了", "输了", "赢了", "承让", "稳了",
        "可惜", "离谱", "心累", "血亏", "亏麻", "好家伙", "稳如老狗",
        "差一点", "gg",
    ],
    "generic": [
        "继续继续", "今天人不多", "都在呢", "这局打得快",
    ],
}

_SPECIAL = {"five_small", "ten_half", "dealer_five_small", "dealer_ten_half",
            "other_five_small", "other_ten_half",
            "dealer_paid_five_small", "dealer_paid_ten_half"}


# ---------------------------------------------------------------- 工具
def _load(store, key):
    raw = store.kv_get(key)
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _save(store, key, value):
    store.kv_set(key, json.dumps(value, ensure_ascii=False))


def _load_used(store):
    raw = store.kv_get("chat:lines_used")
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _save_used(store, used, now_ms):
    fresh = {k: v for k, v in used.items()
             if isinstance(v, (int, float)) and now_ms - int(v) <= DEDUP_MS}
    store.kv_set("chat:lines_used", json.dumps(fresh, ensure_ascii=False))


def _enabled(store):
    return store.kv_get("chat:after_game_enabled") == "1"


def _local(now_ms):
    return datetime.fromtimestamp(now_ms / 1000, TZ)


def _enqueue(store, category, now_ms, rng, prob, delay, extra=None):
    """把一条待发的话术放进队列；未启用/未命中概率时不放。"""
    if not _enabled(store):
        return False
    rng = rng or random.Random()
    if rng.random() > prob:
        return False
    event = {"at_ms": int(now_ms) + rng.randint(*delay), "category": category}
    if extra:
        event.update(extra)
    queue = _load(store, "chat:speech_queue")
    queue = [e for e in queue if isinstance(e, dict)]
    queue.append(event)
    _save(store, "chat:speech_queue", queue[-20:])
    return True


# ---------------------------------------------------------------- 分类
def category_of_player(info):
    """玩家局结算 → 话术类别。info 由 tenhalf 组装。"""
    self_label = str(info.get("self_label") or "")
    dealer_label = str(info.get("dealer_label") or "")
    others = [str(x or "") for x in (info.get("others") or [])]
    if self_label == "5 小":
        return "five_small"
    if self_label.startswith("10.5"):
        return "ten_half"
    if dealer_label == "5 小":
        return "dealer_five_small"
    if dealer_label.startswith("10.5"):
        return "dealer_ten_half"
    if any(x == "5 小" for x in others):
        return "other_five_small"
    if any(x.startswith("10.5") for x in others):
        return "other_ten_half"
    if info.get("self_bust"):
        return "bust"
    if info.get("dealer_bust") or "庄家爆牌" in str(info.get("result_text") or ""):
        return "dealer_bust"
    if any("爆牌" in str(x or "") for x in (info.get("other_results") or [])):
        return "other_bust"
    if str(info.get("outcome") or "") == "win":
        return "win"
    return "lose"


def category_of_dealer(info):
    """开庄结算 → 话术类别。"""
    labels = [str(x or "") for x in (info.get("player_labels") or [])]
    dealer_label = str(info.get("dealer_label") or "")
    if any(x == "5 小" for x in labels):
        return "dealer_paid_five_small"
    if any(x.startswith("10.5") for x in labels):
        return "dealer_paid_ten_half"
    if dealer_label == "5 小":
        return "five_small"
    if dealer_label.startswith("10.5"):
        return "ten_half"
    delta = info.get("dealer_delta")
    try:
        delta = float(delta)
    except (TypeError, ValueError):
        delta = 0.0
    return "dealer_win" if delta > 0 else "dealer_lose"


# ---------------------------------------------------------------- 入队
def enqueue_player(store, info, now_ms=None, rng=None):
    """玩家局结算后入队一句话。"""
    now_ms = now_ms or int(time.time() * 1000)
    category = category_of_player(info)
    return _enqueue(store, category, now_ms, rng, SPEAK_PROB, DELAY_MS)


def enqueue_dealer(store, info, now_ms=None, rng=None):
    """开庄结算后入队一句话。"""
    now_ms = now_ms or int(time.time() * 1000)
    category = category_of_dealer(info)
    return _enqueue(store, category, now_ms, rng, SPEAK_PROB, DELAY_MS)


def enqueue_invite(store, seats, now_ms=None, rng=None):
    """开庄成功后入队邀约；按剩余座位选话术。"""
    now_ms = now_ms or int(time.time() * 1000)
    try:
        seats = int(seats)
    except (TypeError, ValueError):
        seats = 10
    if seats <= 1:
        category = "dealer_invite_one_seat"
    elif seats <= 3:
        category = "dealer_invite_few_seats"
    else:
        category = "dealer_invite"
    return _enqueue(store, category, now_ms, rng, INVITE_PROB, INVITE_DELAY_MS,
                    extra={"seats": seats})


# ---------------------------------------------------------------- 选句与发送
def _pick_line(category, store, rng, now_ms):
    """按类别选一句，7 天内不重复；普通局面有概率换成短句。"""
    pools = [category]
    if category not in _SPECIAL and rng.random() < SHORT_PROB:
        pools = ["short"]
    used = _load_used(store)
    for cat in pools:
        pool = LINES.get(cat) or []
        candidates = [line for line in pool
                      if now_ms - int(used.get(line, 0)) > DEDUP_MS]
        if candidates:
            line = rng.choice(candidates)
            used[line] = now_ms
            _save_used(store, used, now_ms)
            return line
    pool = LINES.get(pools[0]) or []
    return rng.choice(pool) if pool else None


def _quota_remaining(client):
    """读共享掉落剩余；解析不出来返回 None（不拦）。"""
    try:
        data = client.request("GET", "/api/portal/session")
    except Exception:
        return None
    today = ((data.get("profile") or {}).get("todayInfo") or {})
    quota = today.get("randomDropQuota") or {}
    remaining = quota.get("remaining")
    try:
        return int(remaining)
    except (TypeError, ValueError):
        pass
    text = str(today.get("remainingDrops") or "")
    import re
    match = re.search(r"聊天\s*(\d+)", text)
    return int(match.group(1)) if match else None


def tick(client, store, now_ms=None, rng=None):
    """聊条任务每轮调用：把到期的一条话术发出去。"""
    from .actions import say  # 延迟导入，避免循环依赖

    now_ms = now_ms or int(time.time() * 1000)
    rng = rng or random.Random()
    # 开关必须在发送口再查一次：调度任务可能在另一个进程里拿着旧配置。
    # 这是防御性检查——12-02 的 36 条赛后聊天其实都在开关关闭（07:44:53）之前
    # 发出（最后一条 07:17:53），不能当「关了还在发」的 bug 证据。
    if not _enabled(store):
        _save(store, "chat:speech_queue", [])
        return {"sent": False, "reason": "disabled"}
    queue = [e for e in _load(store, "chat:speech_queue") if isinstance(e, dict)]
    # 过期作废（超过 2 分钟才轮到就别说那一局了）
    fresh = [e for e in queue
             if now_ms - int(e.get("at_ms") or 0) <= STALE_MS]
    due = [e for e in fresh if int(e.get("at_ms") or 0) <= now_ms]
    _save(store, "chat:speech_queue", fresh)
    if not due:
        return {"sent": False, "reason": "no_due"}

    last = int(store.kv_get("chat:last_sent_ms") or 0)
    if last and now_ms - last < MIN_GAP_MS:
        return {"sent": False, "reason": "pacing"}

    local = _local(now_ms)
    day_key = f"chat:after_count:{local.strftime('%Y-%m-%d')}"
    hour_key = f"chat:after_hour:{local.strftime('%Y%m%d%H')}"
    if int(store.kv_get(day_key) or 0) >= MAX_PER_DAY:
        return {"sent": False, "reason": "daily_cap"}
    if int(store.kv_get(hour_key) or 0) >= MAX_PER_HOUR:
        return {"sent": False, "reason": "hour_cap"}

    last_drop = int(store.kv_get("last_drop_ms") or 0)
    if last_drop and now_ms - last_drop < DROP_COOLDOWN_MS:
        return {"sent": False, "reason": "drop_cooldown"}

    remaining = _quota_remaining(client)
    if remaining is not None and remaining <= 0:
        store.kv_set(f"chat:no_quota:{local.strftime('%Y%m%d%H')}", "1")
        return {"sent": False, "reason": "no_quota"}

    event = due[0]
    text = _pick_line(str(event.get("category") or "generic"), store, rng, now_ms)
    if not text:
        _save(store, "chat:speech_queue",
              [e for e in fresh if e is not event])
        return {"sent": False, "reason": "no_phrase"}

    _save(store, "chat:speech_queue", [e for e in fresh if e is not event])
    res = say(client, store, text)
    store.kv_set("chat:last_sent_ms", str(now_ms))
    store.kv_set(day_key, str(int(store.kv_get(day_key) or 0) + 1))
    store.kv_set(hour_key, str(int(store.kv_get(hour_key) or 0) + 1))
    if res["hit"]:
        store.kv_set("last_drop_ms", str(now_ms))
        store.log_action("chat", "SUCCESS", f"+{res['amount']} | {text}")
    else:
        store.log_action("chat", "MISS", text)
    return {"sent": True, "hit": res["hit"], "amount": res["amount"],
            "text": text, "category": event.get("category")}


def manual_say(client, store, now_ms=None, rng=None):
    """手动「聊天」按钮：立即发一句通用话术（供验证用，不受队列限制）。"""
    from .actions import say

    now_ms = now_ms or int(time.time() * 1000)
    rng = rng or random.Random()
    remaining = _quota_remaining(client)
    if remaining is not None and remaining <= 0:
        return {"sent": False, "reason": "no_quota"}
    text = _pick_line("generic", store, rng, now_ms)
    if not text:
        return {"sent": False, "reason": "no_phrase"}
    res = say(client, store, text)
    store.kv_set("chat:last_sent_ms", str(now_ms))
    if res["hit"]:
        store.kv_set("last_drop_ms", str(now_ms))
        store.log_action("chat", "SUCCESS", f"+{res['amount']} | {text}")
    else:
        store.log_action("chat", "MISS", text)
    return {"sent": True, "hit": res["hit"], "amount": res["amount"], "text": text}
