"""十点半自动化（策略固定，动作完全由服务端 ``game.actions`` 决定）。

契约：
- ``POST /api/portal/tenhalf/action {requestKey, action, amount?}``（join 带 amount）
- **绝不**调用 ``/tenhalf/start``（不开新桌），绝不开 autoStart/autoSignup

策略（架构师计算，勿改）：
- 未在座且有 join → join，金额只取 ``limits.minAmount``
- 5 张且 ≤10.5 点（5 小）→ 有 stand 就 stand，没有 stand 就**不发请求**，绝不 hit
- ``total < 8`` → hit（含半点，7.5 也要）；``total >= 8`` → stand
- bust/stopped/folded → 什么都不做；单局最多 5 次 hit；每小时 6 局，每天最多 144 局
- 调度每 20 秒一轮（报名窗口实测只有约 30 秒，60 秒轮询会漏掉六成的桌）
- 在座就一直跟到结算：庄家抓牌阶段（dealer_draw）玩家没有 hit，不能提前收工；
  额度只拦新报名，已报名的局（kv open_round）不受小时/日额度限制
- 参与节奏：两局之间至少隔 JOIN_INTERVAL_SECONDS（10 分钟），6 局摊到整小时
  （试行「每小时 6 组」：每组 1 局玩家 + 1 桌开庄，与 auto_dealer 的 9 分钟间隔交替）
"""
import json
import time
import uuid
from datetime import datetime

from .errors import PortalError
from .policy import TZ

__all__ = [
    "tenhalf_turn", "is_five_small",
    "FOLLOW_POLL_SECONDS", "MAX_FOLLOW_SECONDS", "MAX_HITS_PER_GAME", "DAILY_GAME_CAP",
]

DAILY_GAME_CAP = 144  # 6 局/小时 × 24 小时（试行「每小时 6 组」，原 10 局/小时 × 24 = 240）
HOURLY_LIMIT = 6
HOURLY_LIMIT_PEAK = 6
PEAK_START_HOUR = 19
MAX_STAKE = 100      # 只玩 100 底注的桌；minAmount 更高的桌直接跳过，避免 -500 这种单局大亏
MAX_HITS_PER_GAME = 5
FOLLOW_POLL_SECONDS = 1.5   # 官方页面 1.5s 轮询；在座时必须跟到这个节奏
JOIN_WAIT_SECONDS = 30.0    # 报名后 active=false 的重取窗口（等发牌上限见 MAX_FOLLOW_SECONDS）
STAND_SETTLE_WAIT_SECONDS = 20.0  # 停牌后原地等结算的上限，PROBE 才有最终输赢
MAX_FOLLOW_SECONDS = 180.0  # 一局全流程：报名 ≤30 秒 + 庄家抓牌 ≤60 秒 + 玩家要牌 + 结算
DEADLINE_GRACE_MS = 20_000  # 上游 deadline 超过这么久没刷新＝这局卡住/要散了，先收工
OPEN_ROUND_KEY = "tenhalf:open_round"  # 已报名未结算的局号：额度满了也要把这局跟完
JOIN_INTERVAL_SECONDS = 600.0  # 两局之间至少隔 10 分钟：6 局摊到整小时，不一口气打完
LAST_JOIN_KEY = "tenhalf:last_join_ms"  # 上次报名时间（毫秒），用于节奏判断
AWAIT_SETTLE_KEY = "tenhalf:await_settle"  # 写 PROBE 时还没结算的局，下一轮从 history 回填
AWAIT_SETTLE_TTL_MS = 6 * 60 * 1000
DONE_LOG_THROTTLE_MS = 5 * 60 * 1000  # 高频 DONE 日志同类 5 分钟最多记一条（20 秒轮询下否则刷屏）


def _log_done(store, reason: str) -> None:
    """落 DONE 日志，同原因 5 分钟内只记一条。

    只影响日志噪音，不影响返回值与自动开庄判断（那边看的是 result['reason']）。
    """
    key = f"tenhalf:done_log_at:{reason.split(' ', 1)[0]}"
    now_ms = int(time.time() * 1000)
    try:
        last = int(store.kv_get(key) or 0)
    except (TypeError, ValueError):
        last = 0
    if now_ms - last < DONE_LOG_THROTTLE_MS:
        return
    store.kv_set(key, str(now_ms))
    store.log_action("tenhalf", "DONE", reason)


def _hour_key(now: datetime | None = None) -> str:
    """上海时区的「年+小时」串，用作每小时额度计数键。"""
    return (now or datetime.now(TZ)).astimezone(TZ).strftime("%Y%m%d%H")


def _hour_limit(now: datetime | None = None) -> int:
    """本小时可玩局数：普通时段 ``HOURLY_LIMIT`` 局，19 点起 ``HOURLY_LIMIT_PEAK`` 局。"""
    hour = (now or datetime.now(TZ)).astimezone(TZ).hour
    return HOURLY_LIMIT_PEAK if hour >= PEAK_START_HOUR else HOURLY_LIMIT


def _hour_count(store, now: datetime | None = None) -> int:
    """本小时已开出的局数（以 join 成功为准）。"""
    return int(store.kv_get(f"tenhalf:hour_count:{_hour_key(now)}") or 0)


def _bump_hour_count(store, now: datetime | None = None) -> int:
    """本小时局数 +1 并返回新值。"""
    count = _hour_count(store, now) + 1
    store.kv_set(f"tenhalf:hour_count:{_hour_key(now)}", str(count))
    return count


def _today(now: datetime | None = None) -> str:
    """上海时区当天日期串。"""
    return (now or datetime.now(TZ)).astimezone(TZ).strftime("%Y-%m-%d")


def _daily_count(store, now: datetime | None = None) -> int:
    """当天已下注局数；跨日自动归零。"""
    today = _today(now)
    if store.kv_get("tenhalf_date") != today:
        store.kv_set("tenhalf_date", today)
        store.kv_set("tenhalf_count", "0")
        return 0
    return int(store.kv_get("tenhalf_count") or 0)


def is_five_small(hand: dict) -> bool:
    """5 张牌且不超过 10.5 点为 5 小；标签与牌数两种口径都认。"""
    label = str(hand.get("handLabel") or "")
    if "5 小" in label or "五小" in label:
        return True
    try:
        count = int(hand.get("cardCount") or 0)
    except (TypeError, ValueError):
        return False
    raw_total = hand.get("total")
    if raw_total is None or raw_total == "":
        return False
    try:
        total = float(raw_total)
    except (TypeError, ValueError):
        return False
    return count >= 5 and total <= 10.5


def settlement_snapshot(client, round_id: str) -> dict:
    """牌局结束后从上游 history 取本局真实结算。

    POST /tenhalf/action 的响应在结算时可能不带最新 ``self``（甚至为空），
    只靠它写 PROBE 会把「爆牌前一张牌」当成终态（页面就会显示成 2 点却输了）。
    history 的 ``settlement.self`` 是权威结果，用它补全。

    ``results`` 里的同桌玩家可能比 ``self`` 晚一拍出现（实测结算瞬间为空、
    几秒后才有），为空时再取一次，避免「别人五小/十点半」永远检测不到。
    """
    if not round_id:
        return {}
    for attempt in (0, 1):
        try:
            data = client.request("GET", "/api/portal/tenhalf")
        except PortalError:
            return {}
        game = data.get("game") or {}
        found = None
        for item in game.get("history") or []:
            if str(item.get("roundId") or "") != str(round_id):
                continue
            found = item.get("settlement") or {}
            break
        if not found:
            return {}
        me = found.get("self") or {}
        if not me:
            return {}
        results = found.get("results") or []
        if not results and attempt == 0:
            continue  # 再取一次：results 可能刚补上
        others = [
            {"displayName": row.get("displayName"),
             "handLabel": row.get("handLabel"),
             "delta": row.get("delta"),
             "resultText": row.get("resultText")}
            for row in results
        ]
        return {
            "total": me.get("total"),
            "handLabel": me.get("handLabel"),
            "bust": me.get("bust"),
            "outcome": me.get("outcome"),
            "delta": me.get("delta"),
            "multiplier": me.get("multiplier"),
            "resultText": me.get("resultText"),
            "dealerHandLabel": found.get("dealerHandLabel"),
            "dealerBust": any(
                "庄家爆牌" in str(row.get("resultText") or "")
                for row in results
            ),
            "results": others,
        }
    return {}


def _new_key() -> str:
    """生成幂等请求键。"""
    return uuid.uuid4().hex


def _quota_block(store, played: int, hour_count: int, hour_limit: int,
                 daily_cap: int) -> dict | None:
    """小时/日额度拦截：到顶就返回 skip 结果，否则 None。"""
    if played >= daily_cap:
        store.log_action("tenhalf", "DONE", f"daily_limit {played}/{daily_cap}")
        return {"action": "skip", "reason": "daily_limit", "games_today": played}
    if hour_count >= hour_limit:
        _log_done(store, f"hour_limit {hour_count}/{hour_limit}")
        return {"action": "skip", "reason": "hour_limit",
                "games_today": played, "games_this_hour": hour_count}
    return None


def _join_pace_wait(store, now_ms: int) -> bool:
    """参与节奏：距上次报名不足 JOIN_INTERVAL_SECONDS 就还要再等。"""
    try:
        last_join_ms = int(store.kv_get(LAST_JOIN_KEY) or 0)
    except (TypeError, ValueError):
        last_join_ms = 0
    return bool(last_join_ms) and now_ms - last_join_ms < JOIN_INTERVAL_SECONDS * 1000


def _backfill_settlement(store, game) -> None:
    """上一局写 PROBE 时还没结算：这一轮拿到 game.history 后把 settlement 补回去。

    我们的手牌定局（爆牌/停牌）到整局结算常要 20–70 秒，当时只能写过程快照；
    下一轮（20 秒后）GET 到的 history 里通常已经有这一局的结算。
    """
    raw = store.kv_get(AWAIT_SETTLE_KEY) or ""
    if not raw:
        return
    try:
        info = json.loads(raw)
        log_id = int(info.get("id") or 0)
        round_id = str(info.get("roundId") or "")
        at_ms = int(info.get("at_ms") or 0)
    except (TypeError, ValueError):
        store.kv_delete(AWAIT_SETTLE_KEY)
        return
    if not log_id or not round_id:
        store.kv_delete(AWAIT_SETTLE_KEY)
        return
    if time.time() * 1000 - at_ms > AWAIT_SETTLE_TTL_MS:
        store.kv_delete(AWAIT_SETTLE_KEY)  # 太久还没结算：局多半作废了，标记作废
        return
    for item in game.get("history") or []:
        if str(item.get("roundId") or "") != round_id:
            continue
        settlement = item.get("settlement") or {}
        if not settlement:
            return  # 上游还没出结算，下一轮再看
        row = store.action_log_by_id(log_id)
        if not row:
            store.kv_delete(AWAIT_SETTLE_KEY)
            return
        try:
            detail = json.loads(row.get("detail") or "{}")
        except ValueError:
            detail = {}
        detail["settlement"] = settlement
        store.update_action_detail(log_id, json.dumps(detail, ensure_ascii=False))
        store.kv_delete(AWAIT_SETTLE_KEY)
        return


def tenhalf_turn(client, store, daily_cap: int = DAILY_GAME_CAP,
                 max_hits: int = MAX_HITS_PER_GAME,
                 poll_interval: float = FOLLOW_POLL_SECONDS,
                 max_follow_seconds: float = MAX_FOLLOW_SECONDS,
                 sleeper=None, monotonic=None, now: datetime | None = None,
                 wall_ms=None) -> dict:
    """走一局十点半：从报名到停牌/跟牌结束，全部按固定策略执行。"""
    sleep = sleeper or time.sleep
    monotonic = monotonic or time.monotonic
    wall_ms = wall_ms or (lambda: int(time.time() * 1000))

    busy = store.kv_get("dealer_busy") or ""
    if busy:
        try:
            busy_age = time.time() - int(str(busy).rsplit(":", 1)[-1])
        except (TypeError, ValueError):
            busy_age = 0
        if 0 <= busy_age < 600:  # 开庄进行中；超过 10 分钟的残留标记自动失效
            _log_done(store, "dealer_busy")
            return {"action": "skip", "reason": "dealer_busy",
                    "games_today": _daily_count(store, now)}

    played = _daily_count(store, now)
    hour_count = _hour_count(store, now)
    hour_limit = _hour_limit(now)
    # 上一轮报了名还没跟到结算（比如庄家抓牌时先收工了）：这局欠着，
    # 额度到顶也得先跟完——第 6 局报名成功后计数刚好是 6/6
    open_round = store.kv_get(OPEN_ROUND_KEY) or ""
    if not open_round:
        blocked = _quota_block(store, played, hour_count, hour_limit, daily_cap)
        if blocked:
            return blocked
        if _join_pace_wait(store, wall_ms()):
            return {"action": "skip", "reason": "join_pace",
                    "games_today": played, "games_this_hour": hour_count}

    data = client.request("GET", "/api/portal/tenhalf")
    game = data.get("game") or {}
    _backfill_settlement(store, game)
    if not game.get("active"):
        if open_round:
            store.kv_delete(OPEN_ROUND_KEY)  # 上局已经散了，标记作废
        _log_done(store, "no_active_round")
        return {"action": "skip", "reason": "no_active_round", "games_today": played}
    if open_round and str(game.get("roundId") or "") != open_round:
        # 已经换局：上局标记作废，按当前额度重新判定（不能靠旧标记越过额度报名）
        store.kv_delete(OPEN_ROUND_KEY)
        blocked = _quota_block(store, played, hour_count, hour_limit, daily_cap)
        if blocked:
            return blocked
        if _join_pace_wait(store, wall_ms()):
            return {"action": "skip", "reason": "join_pace",
                    "games_today": played, "games_this_hour": hour_count}

    round_id = str(game.get("roundId") or "")
    steps: list = []
    hits = 0
    joined = False
    join_started = None
    awaiting = None          # 已发 hit、正在等这张牌到手：(当时牌数, 当时点数)
    await_rounds = 0         # 等这张牌的轮数
    inactive_checks = 0      # 刚 join 时 active=false 的重取次数
    stand_sent = False       # 已停牌，正在等结算
    stand_deadline = 0.0
    follow_started = monotonic()
    last_self: dict = {}

    while True:
        if not game.get("active"):
            # 刚 join 时上游可能短暂返回 active=false（局在切换）：给几次重取机会；
            # 局真正结算后也会 active=false，这里最多重试 5 次，不会干等 30 秒。
            if (joined and join_started is not None
                    and monotonic() - join_started < JOIN_WAIT_SECONDS
                    and inactive_checks < 5):
                inactive_checks += 1
                sleep(poll_interval)
                data = client.request("GET", "/api/portal/tenhalf")
                game = data.get("game") or {}
                continue
            break
        acts = game.get("actions") or []
        me = game.get("self") or {}
        if me:
            last_self = me
        if me and (me.get("bust") or me.get("folded")):
            break
        if me and me.get("stopped") and not stand_sent:
            break
        try:
            cards = int(me.get("cardCount") or 0)
        except (TypeError, ValueError):
            cards = 0
        raw_total = me.get("total")
        try:
            total = float(raw_total) if raw_total not in (None, "") else None
        except (TypeError, ValueError):
            total = None
        # 十点半最小是半点，0/空都只代表「没有可见点数」，绝不能当 0 点去要牌
        known_total = total if total is not None and total > 0 else None
        # 0 张牌但服务端给了 hit：说明是「发牌后加入」的局，hit 才会发第一张，
        # 不能当成还在等发牌。只有没有 hit 可发时才算未发牌。
        pending_deal = bool(me) and cards == 0 and "hit" not in acts

        action = None
        if stand_sent:
            action = None  # 已停牌：只等结算，不再出牌
        elif "join" in acts and not me and not joined:
            action = "join"
        elif me and is_five_small(me):
            # 5 小是必赢大牌：直接停牌；服务端没给 stand 时宁可不发请求，也绝不 hit
            action = "stand" if "stand" in acts else None
        elif awaiting is not None:
            # 上一次 hit 的牌还没确认到手，绝不再发第二张；等不到就停牌收手
            waited_cards, waited_total = awaiting
            got_card = (cards > waited_cards
                        or (known_total is not None and known_total != waited_total))
            if got_card:
                awaiting = None
                await_rounds = 0
            else:
                await_rounds += 1
                if await_rounds >= 3:
                    awaiting = None
                    await_rounds = 0
                    if "stand" in acts:
                        action = "stand"
        elif pending_deal:
            action = None  # 报名成功但还没发牌：原地等，不 hit
        elif cards == 0 and "hit" in acts:
            action = "hit"  # 发牌后加入：先 hit 拿到第一张
        elif known_total is not None and known_total >= 8:
            if "stand" in acts:
                action = "stand"
        elif "stand" in acts and "hit" not in acts and cards > 0:
            # 服务端只给 stand（例如 5 张封顶/强制停牌）：立刻停，别干等到超时
            action = "stand"
        elif known_total is not None and cards > 0 and "hit" in acts and hits < max_hits:
            action = "hit"
        else:
            action = None

        if action is None:
            if stand_sent:
                # 停牌后等庄家开牌/结算：拿到最终输赢再写 PROBE
                if not game.get("active") or monotonic() >= stand_deadline:
                    break
                sleep(poll_interval)
                data = client.request("GET", "/api/portal/tenhalf")
                game = data.get("game") or {}
                continue
            if not (joined or me):
                break  # 纯观战：立即返回
            if monotonic() - follow_started >= max_follow_seconds:
                break
            # 在座就一直等到轮到自己：庄家抓牌阶段（dealer_draw）玩家没有 hit，
            # 提前收工会整局不要牌。只看上游 deadline 有没有被刷新，超过宽限没刷新＝卡住
            deadline = int(game.get("deadlineAtMs") or 0)
            if deadline and wall_ms() >= deadline + DEADLINE_GRACE_MS:
                break
            sleep(poll_interval)
            data = client.request("GET", "/api/portal/tenhalf")
            game = data.get("game") or {}
            continue

        if action == "join":
            # 报名截止前 2 秒内不再 join：GET 与 POST 之间窗口关闭会把我们带进
            # 已过发牌阶段的局（self 0 张牌），只能白丢底注。
            join_deadline = int(game.get("deadlineAtMs") or 0)
            if join_deadline and join_deadline - wall_ms() < 2000:
                store.log_action("tenhalf", "DONE", "join_too_late")
                return {"action": "skip", "reason": "join_too_late",
                        "steps": steps, "games_today": played}
            if played >= daily_cap or _hour_count(store, now) >= _hour_limit(now):
                break  # 循环内二次兜底：绝不因中间态越过小时/日上限
            # 本小时共享掉落额度已满：再报名只会白打一局（玩家局期望 -14/局），
            # 额度要等下一小时重置，直接收工。
            if _drop_quota_full(store):
                store.log_action("tenhalf", "DONE", "drop_quota_full")
                return {"action": "skip", "reason": "drop_quota_full",
                        "steps": steps, "games_today": played}

        amount = int((game.get("limits") or {}).get("minAmount") or 100)
        if action == "join" and amount > MAX_STAKE:
            store.log_action("tenhalf", "DONE", f"stake_too_high {amount}")
            return {"action": "skip", "reason": "stake_too_high",
                    "amount": amount, "games_today": played}

        body: dict = {"requestKey": _new_key(), "action": action}
        if action == "join":
            body["amount"] = amount
        try:
            resp = client.request("POST", "/api/portal/tenhalf/action", json=body)
        except PortalError as exc:
            # 报名窗口在 GET 与 POST 之间关闭是正常竞态：记为 DONE，不污染失败熔断
            if action == "join" and "报名已结束" in (exc.message or ""):
                store.log_action("tenhalf", "DONE", "join_closed")
                return {"action": "skip", "reason": "join_closed",
                        "steps": steps, "games_today": played}
            if action == "hit":
                # 发牌还没到就发 hit 可能被拒：不记 FAILED，退一轮再试
                awaiting = None
                await_rounds = 0
                sleep(poll_interval)
                game = (client.request("GET", "/api/portal/tenhalf").get("game") or {})
                continue
            raise
        steps.append(action)
        game = resp.get("game") or {}
        if game.get("self"):
            last_self = game.get("self") or {}
        if action == "join":
            joined = True
            join_started = monotonic()
            played += 1
            store.kv_set("tenhalf_count", str(played))
            _bump_hour_count(store, now)
            store.kv_set(OPEN_ROUND_KEY, str(game.get("roundId") or round_id or ""))
            store.kv_set(LAST_JOIN_KEY, str(wall_ms()))
        if action == "hit":
            hits += 1
            awaiting = (cards, known_total)
            await_rounds = 0
            if hits >= max_hits:
                break
        if action == "stand":
            stand_sent = True
            stand_deadline = monotonic() + STAND_SETTLE_WAIT_SECONDS
            # 不 break：继续轮询到结算，PROBE 才有最终 outcome

    if steps:
        # join 和出牌可能分在两个调度轮次里（报名截止前 join、下一轮才发牌）：
        # 只要本轮出了牌（hit/stand），结算也要落 PROBE，否则「最近一局」会停在报名快照。
        if joined or any(step in ("hit", "stand") for step in steps):
            round_id_final = round_id or str(game.get("roundId") or "")
            final_self = game.get("self") or last_self or {}
            final_dealer = game.get("dealer") or {}
            # 牌局已结束：POST 响应里的 self 可能停在结算前一张牌，改用上游结算校正
            settlement = {} if game.get("active") else settlement_snapshot(client, round_id_final)
            if settlement:
                final_self = dict(final_self)
                for key in ("total", "handLabel", "bust"):
                    if settlement.get(key) is not None:
                        final_self[key] = settlement[key]
                final_self["status"] = (
                    "爆牌" if settlement.get("bust")
                    else {"win": "赢", "lose": "输", "push": "和"}.get(
                        str(settlement.get("outcome")), "已结算"))
            probe_id = store.log_action("tenhalf", "PROBE", json.dumps({
                "roundId": round_id_final,
                "steps": steps,
                "phase": game.get("phase"),
                "self": {key: final_self.get(key) for key in
                         ("total", "handLabel", "cardCount", "bust", "stopped",
                          "folded", "status", "betAmount", "cards")},
                "selfKeys": sorted(final_self.keys()),
                "fiveSmall": is_five_small(final_self),
                "dealer": {key: final_dealer.get(key) for key in
                           ("total", "handLabel", "bust", "stopped", "status", "cards")},
                "settlement": settlement,
                "deadlineAtMs": game.get("deadlineAtMs"),
            }, ensure_ascii=False))
            if not settlement:
                # 手牌定局时整局还没结算：记下这条 PROBE，下一轮用 history 回填 settlement
                store.kv_set(AWAIT_SETTLE_KEY, json.dumps({
                    "id": probe_id, "roundId": round_id_final,
                    "at_ms": int(time.time() * 1000),
                }))
            # 赛后一句话：按结算细分话术入队（开关关闭时 speech 内部自动跳过）
            try:
                from . import speech
                others = (settlement or {}).get("results") or []
                speech.enqueue_player(store, {
                    "self_label": final_self.get("handLabel"),
                    "self_bust": bool(final_self.get("bust")),
                    "dealer_label": ((settlement or {}).get("dealerHandLabel")
                                     or final_dealer.get("handLabel")),
                    "dealer_bust": bool((settlement or {}).get("dealerBust")
                                        or final_dealer.get("bust")),
                    "others": [row.get("handLabel") for row in others],
                    "other_results": [row.get("resultText") for row in others],
                    "outcome": (settlement or {}).get("outcome"),
                    "result_text": (settlement or {}).get("resultText"),
                }, now_ms=int(time.time() * 1000))
            except Exception:
                pass
        store.log_action("tenhalf", "SUCCESS", f"{steps} games_today={played}")
    else:
        _log_done(store, "no_action_for_state")
    return {"action": steps[0] if steps else "skip", "steps": steps,
            "joined": joined, "games_today": played}


DEALER_HOURLY_CAP = 0     # 0 = 不限制（2026-12-01 用户确认：只按共享掉落额度停）
DEALER_DAILY_CAP = 0      # 0 = 不限制
DEALER_STAKE = 100        # 开桌时填的「单人下注上限」，庄家需准备 10 倍本金


def _drop_quota_full(store) -> bool:
    """本小时共享掉落额度已满就不开庄（开庄拿不到掉落，只剩牌桌波动）。"""
    try:
        snap = json.loads(store.kv_get("quota_snapshot") or "{}")
    except (TypeError, ValueError):
        return False
    quota = (snap or {}).get("drop_quota") or {}
    remaining = quota.get("remaining")
    if remaining is None:
        return False
    try:
        remaining = int(remaining)
    except (TypeError, ValueError):
        return False
    resets = quota.get("resets_at_ms")
    now_ms = int(time.time() * 1000)
    if resets:
        try:
            if now_ms >= int(resets):
                remaining = int(quota.get("limit") or 0)
        except (TypeError, ValueError):
            pass
    return remaining <= 0


def _dealer_view(hand: dict) -> dict:
    """庄家视角的牌面快照。"""
    return {key: hand.get(key) for key in
            ("total", "handLabel", "cardCount", "bust", "stopped", "status", "cards")}


def tenhalf_dealer(client, store, amount: int = DEALER_STAKE,
                   daily_cap: int = DEALER_DAILY_CAP,
                   hour_cap: int = DEALER_HOURLY_CAP,
                   poll_interval: float = FOLLOW_POLL_SECONDS,
                   max_follow_seconds: float = 180.0,
                   sleeper=None, monotonic=None, now: datetime | None = None) -> dict:
    """开一桌当庄，并按庄家规则（<8 要牌、>=8 停牌）跟到结算。

    只在没有牌桌时开；不调用上游 autoStart。庄家不下注，赔率风险由上注玩家决定：
    玩家赢照赔、出「5 小」按 5 倍赔，庄家自己爆牌时所有玩家都赢。
    """
    sleep = sleeper or time.sleep
    monotonic = monotonic or time.monotonic
    local = (now or datetime.now(TZ)).astimezone(TZ)
    day_key = f"dealer_count:{local.strftime('%Y-%m-%d')}"
    count = int(store.kv_get(day_key) or 0)
    if daily_cap and count >= daily_cap:
        store.log_action("tenhalf_dealer", "DONE", f"daily_limit {count}/{daily_cap}")
        return {"action": "skip", "reason": "daily_limit", "dealer_today": count}

    hour_key = f"dealer_hour:{local.strftime('%Y%m%d%H')}"
    hour_count = int(store.kv_get(hour_key) or 0)
    if hour_cap and hour_count >= hour_cap:
        store.log_action("tenhalf_dealer", "DONE", f"hour_limit {hour_count}/{hour_cap}")
        return {"action": "skip", "reason": "hour_limit", "dealer_today": count}

    if _drop_quota_full(store):
        store.log_action("tenhalf_dealer", "DONE", "drop_quota_full")
        return {"action": "skip", "reason": "drop_quota_full", "dealer_today": count}

    data = client.request("GET", "/api/portal/tenhalf")
    game = data.get("game") or {}
    if game.get("active"):
        store.log_action("tenhalf_dealer", "DONE", "table_busy")
        return {"action": "skip", "reason": "table_busy"}

    start_limit = game.get("startLimit") or {}
    creation = game.get("gameCreation") or {}
    if game.get("canStart") is False or start_limit.get("canStart") is False or creation.get("paused"):
        message = (start_limit.get("message") or creation.get("message") or "开局冷却中")
        store.log_action("tenhalf_dealer", "DONE", f"cannot_start {message}")
        return {"action": "skip", "reason": "cannot_start", "message": message}

    try:
        resp = client.request("POST", "/api/portal/tenhalf/start",
                              json={"amount": int(amount), "requestKey": _new_key()})
    except PortalError as exc:
        message = str(exc.message or "")
        # 选桌/抢空档失败是正常竞态，不算失败，避免污染熔断
        if "正在进行" in message or "已有" in message:
            store.log_action("tenhalf_dealer", "DONE", "table_busy")
            return {"action": "skip", "reason": "table_busy"}
        raise

    store.kv_set(day_key, str(count + 1))
    store.kv_set(hour_key, str(hour_count + 1))
    game = resp.get("game") or {}
    round_id = str(game.get("roundId") or "")
    store.kv_set("dealer_busy", f"{round_id or '1'}:{int(time.time())}")
    # 开庄成功：报名窗口内喊一句邀约（同一桌只喊一次）
    try:
        from . import speech
        seats = 10 - len(game.get("players") or [])
        speech.enqueue_invite(store, seats=seats, now_ms=int(time.time() * 1000))
    except Exception:
        pass
    steps = ["start"]
    started = monotonic()
    settled = None
    last_dealer = game.get("dealer") or {}
    hits = 0
    invalid_hits = 0
    stand_sent = False
    awaiting_card = None   # 已发 hit、正在等这张牌到手：(当时的牌数, 当时的点数)
    await_rounds = 0       # 等这张牌的轮数
    unseen_waits = 0       # 有牌但点数一直看不到的轮数

    while monotonic() - started < max_follow_seconds:
        dealer = game.get("dealer") or {}
        if dealer:
            last_dealer = dealer
        actions = game.get("actions") or []
        if dealer.get("isSelf") and actions and not stand_sent:
            raw_total = dealer.get("total")
            try:
                total = float(raw_total) if raw_total not in (None, "") else None
            except (TypeError, ValueError):
                total = None
            try:
                cards = int(dealer.get("cardCount") or 0)
            except (TypeError, ValueError):
                cards = 0
            phase = game.get("phase")
            bust = bool(dealer.get("bust"))
            stopped = bool(dealer.get("stopped") or dealer.get("folded"))
            # 十点半最小牌是半点，不存在 0 点：total<=0 一律按「点数未知」处理。
            known_total = total if total is not None and total > 0 else None
            if known_total is not None:
                unseen_waits = 0

            # 关键：一块一张地要牌。上一次 hit 的牌没确认到手之前，绝不发下一次 hit。
            # POST 响应可能还是旧牌面（cardCount/total 都没更新），拿它判断「还没到 8 点」
            # 会连要两张；而一张 10 点就已经该停牌，再要第二张几乎必爆。
            give_up = False
            if awaiting_card is not None:
                waited_cards, waited_total = awaiting_card
                got_card = (cards > waited_cards
                            or (known_total is not None and known_total != waited_total))
                if got_card:
                    awaiting_card = None
                    await_rounds = 0
                else:
                    await_rounds += 1
                    if await_rounds >= 2:
                        # 等了两轮仍没看到这张牌：不再盲要，能停就停，避免整局卡死。
                        awaiting_card = None
                        await_rounds = 0
                        give_up = True

            action = None
            if give_up:
                action = "stand" if "stand" in actions else None
            elif awaiting_card is None and not bust and not stopped:
                pending_deal = (cards == 0 and phase != "dealer_draw")
                if pending_deal:
                    action = None
                elif known_total is not None and known_total >= 8:
                    if "stand" in actions:
                        action = "stand"
                elif known_total is not None:
                    # 点数已知且未到 8 点：只再要一张，要完必须重新确认牌面。
                    if "hit" in actions and hits < MAX_HITS_PER_GAME:
                        action = "hit"
                elif cards == 0:
                    # 一张牌都没有：dealer_draw 阶段必须主动要第一张。
                    if phase == "dealer_draw" and "hit" in actions:
                        action = "hit"
                else:
                    # 有牌但点数不可见：绝不盲要；最多等两轮，仍看不到就停牌收手。
                    unseen_waits += 1
                    if unseen_waits >= 2 and "stand" in actions:
                        action = "stand"
            if action:
                try:
                    payload = client.request("POST", "/api/portal/tenhalf/action",
                                             json={"requestKey": _new_key(), "action": action})
                except PortalError:
                    # dealer_draw 首张牌还没发就发 hit，可能被服务端当成无效动作拒掉：
                    # 不记 FAILED（否则熔断把后面的局全挡掉），退一步轮询等发牌
                    if action == "hit" and cards == 0 and invalid_hits < 2:
                        invalid_hits += 1
                        sleep(poll_interval)
                        game = (client.request("GET", "/api/portal/tenhalf").get("game") or {})
                        continue
                    raise
                game = payload.get("game") or {}
                steps.append(action)
                if action == "hit":
                    hits += 1
                    awaiting_card = (cards, known_total)
                    await_rounds = 0
                if action == "stand":
                    stand_sent = True
                continue

        sleep(poll_interval)
        current = (client.request("GET", "/api/portal/tenhalf").get("game") or {})
        game = current
        for item in current.get("history") or []:
            if str(item.get("roundId") or "") == round_id:
                settled = item
                break
        if settled:
            break
        if not current.get("active") and not (current.get("dealer") or {}).get("isSelf"):
            # 桌已散但历史里还没出现：再等两轮看结算
            if monotonic() - started > 30:
                break

    settlement = (settled or {}).get("settlement") or {}
    players = settlement.get("results") or []
    summary = {
        "roundId": round_id,
        "steps": steps,
        "dealer": _dealer_view(last_dealer),
        "dealerDelta": settlement.get("dealerDelta"),
        "dealerHandLabel": settlement.get("dealerHandLabel"),
        "players": len(players),
        "results": [{"displayName": row.get("displayName"),
                     "handLabel": row.get("handLabel"),
                     "delta": row.get("delta"),
                     "resultText": row.get("resultText")} for row in players],
        "rakeTotal": settlement.get("rakeTotal"),
        "dealer_today": count + 1,
    }
    store.kv_set("dealer_busy", "")
    store.log_action("tenhalf_dealer", "PROBE" if settled else "DONE",
                     json.dumps(summary, ensure_ascii=False))
    # 当庄结算：按被 5 小 / 被 10.5 / 普通输赢入队一句话
    if settled:
        try:
            from . import speech
            speech.enqueue_dealer(store, {
                "dealer_label": settlement.get("dealerHandLabel"),
                "dealer_delta": settlement.get("dealerDelta"),
                "player_labels": [row.get("handLabel") for row in players],
            }, now_ms=int(time.time() * 1000))
        except Exception:
            pass
    return {"action": "start", **summary}
