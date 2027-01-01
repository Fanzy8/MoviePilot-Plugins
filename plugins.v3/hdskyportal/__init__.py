"""HDSky 门户助手：把 hdsky-web 容器的全部业务移植为 MoviePilot V3 插件。

设计边界（对应计划第 2 节）：
- 不启动 FastAPI/uvicorn，不监听端口；调度、配置页、通知全部复用宿主。
- 不读 MP 站点 cookie 表；HDSky 门户 cookie 独立存在插件数据目录。
- 所有写动作都经过 policy（窗口、鉴权、熔断、小时额度），手动 API 也不例外。
"""
import json
import re
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any, Dict, List, Optional, Tuple

from app.schemas.types import MessageType
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

from . import actions, gamedrops, lucky, quota, speech, wallet
from .actions import (
    chat_daily,
    checkin,
    checkin_due,
    checkin_target_minute,
    claim_cici,
    claim_redpackets,
    horse_daily,
    run_checkin,
    say,
    spin_free,
    window_key,
    window_segments,
)
from .auth import EXPIRED, MISSING, OK, UNKNOWN, Auth, read_cookie, write_cookie
from .chat_pool import ChatPool, time_buckets
from .client import PortalClient
from .gamedrops import poll_drops
from .errors import (
    AUTH_EXPIRED,
    AUTH_MISSING,
    CSRF_REJECTED,
    INVALID_RESPONSE,
    QUOTA_EXCEEDED,
    RATE_LIMITED,
    SERVER_ERROR,
    PortalError,
)
from . import alerts
from .policy import DEFAULT_OFF, DEFAULT_ON, TZ, Policy
from .quota import parse_remaining_drops, snapshot
from .wallet import daily_series, ledger_page, poll_ledger, stats
from .store import Store
from .tenhalf import (
    DAILY_GAME_CAP,
    DEALER_DAILY_CAP,
    _hour_count as tenhalf_hour_count,
    _hour_limit as tenhalf_hour_limit,
    is_five_small,
    tenhalf_dealer,
    tenhalf_turn,
)
from .watchdrop import claim_watchdrop

__all__ = [
    "HdskyPortal",
    "Auth", "Store", "PortalClient", "PortalError", "Policy", "ChatPool",
    "OK", "EXPIRED", "MISSING", "UNKNOWN",
    "read_cookie", "write_cookie",
    "AUTH_EXPIRED", "AUTH_MISSING", "CSRF_REJECTED", "RATE_LIMITED",
    "SERVER_ERROR", "INVALID_RESPONSE", "QUOTA_EXCEEDED",
    "parse_remaining_drops", "snapshot", "wallet",
    "tenhalf_turn", "is_five_small", "time_buckets", "claim_watchdrop",
    "poll_drops",
    "DEFAULT_ON", "DEFAULT_OFF",
]

# 只读轮询动作：没有独立开关，默认常开
READONLY_ACTIONS = ("gamedrops", "quota", "ledger", "lucky")
# 手动 API 允许触发的动作（只读轮询也开放，便于排查）
MANUAL_ACTIONS = ("checkin", "spin", "cici", "redpacket", "horse", "chat",
                  "tenhalf", "tenhalf_dealer", "watchdrop", "ledger", "quota", "gamedrops", "lucky")
# 掉落次数上限不再写死：2026-12 起服务端把聊天/游戏合并成共享池，
# 由 session 的 randomDropQuota.limit 给出（当前 4 次/小时），页面直接读快照。
# 手动触发可以被人为覆盖的拦截原因；鉴权绝不让步。
# 熔断放开给手动：用户点了按钮就是显式要求试一次（禁言/维护这类站点状态解除后
# 靠它立即验证，不用干等冷却），失败也只多一条日志，不会绕过鉴权。
MANUAL_OVERRIDABLE = ("switch_off", "outside_window", "hour_quota", "circuit_open")
# 间隔任务（秒），与计划第 5 节一致
# 抽奖按 10 分钟打底：22:00–24:00 每轮都跑，其余时段由 _spin_due 节流回 30 分钟
SPIN_FAST_HOUR = 22
SPIN_FAST_INTERVAL = 10 * 60
SPIN_SLOW_INTERVAL = 30 * 60
# job_last_run 记的是执行完成时刻，调度触发点总在前面几百毫秒；不留余量会每轮都差一点点被吞掉
SPIN_DUE_GRACE = 120
INTERVALS = {
    "HdskySpin": SPIN_FAST_INTERVAL,
    "HdskyCici": 2 * 60,
    "HdskyRedpacket": 3 * 60,
    "HdskyHorse": 15 * 60,
    "HdskyGamedrops": 60,
    "HdskyQuota": 10 * 60,
    "HdskyChat": 15,
    "HdskyTenhalf": 20,  # 报名窗口实测约 30 秒，20 秒一轮才能不漏桌（原 60 秒漏掉约六成）
    "HdskyLedger": 5 * 60,
    "HdskyWatchdrop": 60,
    "HdskyLucky": 20 * 60,
}
SKIP_LOG_INTERVAL_MS = 10 * 60 * 1000
DEALER_HOUR_TARGET = 6       # 白天（0–19 点）每小时开庄桌数（试行「每小时 6 组」）
DEALER_NIGHT_HOUR = 19       # 19 点起降为 DEALER_NIGHT_TARGET（实测 19–23 点庄家 -48/桌）
DEALER_NIGHT_TARGET = 2      # 19–24 点每小时开庄桌数（试行：挑 1–2 桌）
DEALER_START_MINUTE = 0      # 整点即可开（6 组摊到整小时，不再等 :30）
DEALER_RETRY_MS = 60_000     # 开庄尝试最小间隔（上游 3 分钟冷却由 startLimit 挡）
DEALER_GAP_DAY_MS = 9 * 60 * 1000     # 白天两桌开庄最小间隔（6 桌/小时 ≈ 10 分钟一桌）
DEALER_GAP_NIGHT_MS = 25 * 60 * 1000  # 晚间两桌开庄最小间隔（2 桌/小时 ≈ 30 分钟一桌）
DEALER_START_KEY = "tenhalf:dealer_start_ms"  # 上次成功开庄时刻（毫秒），用于间隔


class HdskyPortal(_PluginBase):
    """HDSky 门户自动化插件（签到、掉宝、红包、养马、十点半、观影掉落）。"""

    plugin_name = "空之门户"
    plugin_desc = "签到用"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.9.13"
    plugin_author = "Fanzy8"
    author_url = "https://github.com/Fanzy8"
    plugin_config_prefix = "hdskyportal_"
    plugin_order = 50
    auth_level = 1

    def __init__(self) -> None:
        """初始化运行状态与内部组件占位。"""
        super().__init__()
        self._enabled = False
        self._config: Dict[str, Any] = {}
        self.store: Optional[Store] = None
        self.client: Optional[PortalClient] = None
        self.auth: Optional[Auth] = None
        self.policy: Optional[Policy] = None
        self._pool: Optional[ChatPool] = None

    # ------------------------------------------------------------ 生命周期
    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """读取插件配置，建立数据目录、状态库、鉴权、客户端与裁决器。

        保存配置会触发宿主重建本插件，所以这里每次都重新建一套组件并丢弃旧引用。
        """
        config = config or {}
        self._config = config
        self._enabled = bool(config.get("enabled"))
        self._pool = None

        data_path = self.get_data_path()
        self.store = Store(str(data_path / "hdsky.db"))
        self.store.init()
        # 赛后一句话开关落到 kv：tenhalf 子模块不接触插件配置，只认这个标记
        self.store.kv_set("chat:after_game_enabled",
                          "1" if config.get("chat_after_game") else "0")

        cookie_path = data_path / "cookie.txt"
        cookie = str(config.get("cookie") or "").strip()
        if cookie:
            write_cookie(cookie_path, cookie)

        self.auth = Auth(self.store, cookie_path, self._notify)
        # 重载时 self.store 会被置空；回调必须抓住当前这个 Store，否则 CSRF 刷新会写 None
        csrf_store = self.store
        self.client = PortalClient(
            cookie_path,
            csrf=self.store.kv_get("csrf") or "",
            on_csrf_refresh=lambda token: csrf_store.kv_set("csrf", token),
        )
        self.auth.bind(self.client)
        self.policy = Policy(
            self.store,
            switch_provider=self._switch_on,
            cookie_reader=lambda: read_cookie(cookie_path),
            clock=self._now,
        )
        if self._enabled and read_cookie(cookie_path):
            try:
                self.auth.verify()
            except Exception as exc:  # 初始化失败不阻塞插件加载
                logger.warn(f"HDSky 门户助手 cookie 校验失败：{exc!r}")

    def stop_service(self) -> None:
        """停用插件：释放内部引用，不碰宿主调度器与线程。"""
        self._enabled = False
        self.auth = None
        self.client = None
        self.store = None
        self.policy = None
        self._pool = None

    def get_state(self) -> bool:
        """返回插件启用状态。"""
        return self._enabled

    # ------------------------------------------------------------ 小工具
    def _switch_on(self, action: str) -> bool:
        """动作开关：配置优先；只读轮询默认常开，chat/tenhalf 默认关。"""
        if action in READONLY_ACTIONS:
            return True
        if action == "tenhalf_dealer":
            action = "tenhalf"  # 开庄与十点半共用开关，避免多一个无人值守的写动作
        if action == "chat":
            # 聊天有两种模式：旧的窗口连发（chat）和新的赛后一句话（chat_after_game）
            return bool(self._config.get("chat")) or bool(self._config.get("chat_after_game"))
        default = action in DEFAULT_ON
        value = self._config.get(action)
        return default if value is None else bool(value)

    def _now(self) -> datetime:
        """返回上海时区的当前时间。"""
        return datetime.now(TZ)

    def _now_ms(self) -> int:
        """返回当前毫秒时间戳。"""
        return int(self._now().timestamp() * 1000)

    def _notify(self, title: str, text: str) -> None:
        """按配置开关发一条插件通知。"""
        if not self._config.get("notify", True):
            return
        try:
            self.post_message(mtype=MessageType.Plugin, title=title, text=text)
        except Exception as exc:  # 通知失败不能影响业务
            logger.warn(f"HDSky 门户助手通知发送失败：{exc!r}")

    def _alert_failure(self, store, action: str, detail: str, code: str) -> None:
        """记一次失败并按 alerts 规则推「连续失败」告警（达阈值、带冷却）。"""
        try:
            msg = alerts.note_failure(store, self._now_ms(), action, detail, code)
            if msg:
                self._notify(*msg)
        except Exception as exc:  # 告警自身出错不能影响业务
            logger.warn(f"HDSky 失败告警处理异常：{exc!r}")

    def _alert_success(self, store) -> None:
        """记一次成功；此前推过告警就补一条「已恢复」。"""
        try:
            msg = alerts.note_success(store, self._now_ms())
            if msg:
                self._notify(*msg)
        except Exception as exc:
            logger.warn(f"HDSky 恢复通知处理异常：{exc!r}")

    def _kv_json(self, key: str) -> dict:
        """读一个 JSON 形式的 kv，坏数据当空字典。"""
        if not self.store:
            return {}
        raw = self.store.kv_get(key)
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def _log_skip(self, action: str, reason: str, store=None) -> None:
        """policy 拦截日志：同一动作同一原因 10 分钟内最多一条（chat 15 秒一次太吵）。"""
        store = store or self.store
        if store is None:
            return
        now_ms = self._now_ms()
        key = f"{action}:policy_skip_logged:{reason}"
        last = store.kv_get(key)
        if last and now_ms - int(last) < SKIP_LOG_INTERVAL_MS:
            return
        store.log_action(action, "SKIPPED", reason, at_ms=now_ms)
        store.kv_set(key, str(now_ms))

    def _interval_start(self, job_id: str, seconds: int) -> datetime:
        """用上次执行时间计算下次起点，避免保存配置把倒计时重置成一个整间隔。"""
        raw = self.store.kv_get(f"job_last_run:{job_id}")
        now = datetime.now(timezone.utc)
        if raw:
            try:
                nxt = datetime.fromtimestamp(
                    int(raw) / 1000, tz=timezone.utc) + timedelta(seconds=seconds)
                return nxt if nxt > now else now + timedelta(seconds=5)
            except (TypeError, ValueError, OSError):
                pass
        return now + timedelta(seconds=seconds)

    def _run(self, action: str, fn, manual: bool = False) -> Tuple[bool, str, Any]:
        """统一执行入口：开关 → policy → 执行 → 记录结果。

        SKIPPED 绝不写成 FAILED，否则被拦下的那一轮会污染熔断统计。
        重载插件时 stop_service 会把 self.store/client 置空；这里先抓本地引用，
        避免旧任务在重载窗口里写库触发 AttributeError（会在 MP 通知里刷 traceback）。
        """
        store = self.store
        client = self.client
        policy = self.policy
        if not self._enabled or store is None or client is None or policy is None:
            return False, "disabled", None
        if not manual and not self._switch_on(action):
            return False, "switch_off", None
        # 只读轮询（游戏掉落/额度/流水/奖品池）不吃活跃窗口与小时额度：
        # 旧容器同样 24 小时轮询，否则凌晨的结算流水会整夜不入账。
        if action not in READONLY_ACTIONS:
            ok, reason = policy.may(action, self._now())
            if not ok:
                # 手动触发：开关/窗口/小时额度可被人为覆盖（点了就是要执行）；
                # 鉴权与熔断是安全底线，手动也不放行。
                if not (manual and reason in MANUAL_OVERRIDABLE):
                    self._log_skip(action, reason, store)
                    return False, reason, None
        job_key = f"job_last_run:Hdsky{action.title()}"
        try:
            result = fn(client, store)
            store.kv_set(job_key, str(self._now_ms()))
            self._alert_success(store)
            return True, "ok", result
        except PortalError as exc:
            store.kv_set(job_key, str(self._now_ms()))
            policy.note_result(action, "FAILED", f"{exc.code}: {exc.message}")
            self._alert_failure(store, action, f"{exc.code}: {exc.message}", exc.code)
            if exc.code == AUTH_EXPIRED:
                store.kv_set("auth_state", EXPIRED)
                self._notify("HDSky cookie 失效",
                             "请重新登录 HDSky 门户并更新插件 Cookie。")
            return False, f"{exc.code}: {exc.message}", None
        except Exception as exc:  # 绝不让异常杀死宿主调度器
            try:
                store.kv_set(job_key, str(self._now_ms()))
                policy.note_result(action, "FAILED", f"unexpected: {exc!r}")
            except Exception:
                pass
            self._notify("HDSky 任务异常", f"{action}：{str(exc)[:200]}")
            self._alert_failure(store, action, repr(exc), "UNEXPECTED")
            return False, repr(exc), None

    def _pool_or_new(self, store=None) -> ChatPool:
        """歌词池惰性单例；重载窗口内 store 为空时拒绝创建，避免把 None 传进池子。"""
        store = store or self.store
        if store is None:
            raise RuntimeError("插件正在重载，聊天任务跳过")
        if self._pool is None:
            self._pool = ChatPool(store)
        return self._pool

    # ------------------------------------------------------------ 定时任务体
    def _job_checkin(self) -> None:
        """签到任务：07:00–07:59 内按当天随机分钟行动，之前零 HTTP。"""
        self._run("checkin", actions.run_checkin)

    def _job_spin(self) -> None:
        """免费抽奖任务：22:00–24:00 每 10 分钟一轮，其余时段 30 分钟一轮。

        机会来自「当天聊天+游戏掉落每满 2,000 银元得 1 次」，0 点清零。
        23:30 之后才攒满的那颗，若还按 30 分钟等就跨过 0 点作废，
        所以收尾两小时加密轮询；其他时段维持原频率，不多发请求。
        """
        if not self._spin_due():
            return
        self._run("spin", actions.spin_free)

    def _spin_due(self) -> bool:
        """按上次真正执行的时间判断是否到点：22 点后 10 分钟，其余 30 分钟。"""
        store = self.store
        if store is None:
            return False
        raw = store.kv_get("job_last_run:HdskySpin")
        if not raw:
            return True
        try:
            last = int(raw)
        except (TypeError, ValueError):
            return True
        interval = SPIN_FAST_INTERVAL if self._now().hour >= SPIN_FAST_HOUR else SPIN_SLOW_INTERVAL
        return self._now_ms() - last >= (interval - SPIN_DUE_GRACE) * 1000

    def _job_cici(self) -> None:
        """呲呲呲掉落任务。"""
        self._run("cici", partial(actions.claim_cici, notifier=self._notify))

    def _job_redpacket(self) -> None:
        """红包任务。"""
        self._run("redpacket", actions.claim_redpackets)

    def _job_horse(self) -> None:
        """养马任务。"""
        self._run("horse", partial(actions.horse_daily, notifier=self._notify))

    def _job_gamedrops(self) -> None:
        """游戏掉落游标任务。"""
        self._run("gamedrops", gamedrops.poll_drops)

    def _job_quota(self) -> None:
        """额度快照任务。"""
        self._run("quota", quota.snapshot)

    def _job_chat(self) -> None:
        """聊天掉宝任务：15 秒调度。

        ``chat_after_game`` 开：赛后一句话（按对局结果排队，5-25 秒后发一条）；
        否则走旧的窗口连发（``actions.chat_daily``）。
        """
        if self._config.get("chat_after_game"):
            self._run("chat", speech.tick)
        else:
            self._run("chat", lambda client, store: actions.chat_daily(
                client, store, self._pool_or_new(store)))

    def _job_tenhalf(self) -> None:
        """十点半任务：内部 1.5 秒跟牌，最长 180 秒；按小时定额自动开庄。"""
        self._refresh_quota_snapshot()
        ok, reason, result = self._run("tenhalf", tenhalf_turn)
        self._maybe_auto_dealer(reason, result)

    def _refresh_quota_snapshot(self, max_age_ms: int = 120_000) -> None:
        """共享掉落额度快照超过 2 分钟就刷新：额度满了要及时拦新局。

        HdskyQuota 固定 10 分钟一轮，撞上额度打满的那几分钟还会继续开局；
        开局前按需补刷一次（只读 GET /api/portal/session）。
        """
        store = self.store
        if store is None:
            return
        try:
            snap = json.loads(store.kv_get("quota_snapshot") or "{}")
        except (TypeError, ValueError):
            snap = {}
        try:
            at_ms = int((snap or {}).get("at_ms") or 0)
        except (TypeError, ValueError):
            at_ms = 0
        if self._now_ms() - at_ms < max_age_ms:
            return
        self._run("quota", quota.snapshot)

    def _maybe_auto_dealer(self, reason: str, result) -> None:
        """按小时定额开庄：0–19 点每小时 6 桌，19–24 点每小时 2 桌。

        试行「每小时 6 组」：每组 1 局玩家 + 1 桌开庄，按 DEALER_GAP_DAY_MS（9 分钟）
        摊到整小时；19–23 点实测庄家 -48/桌，只放 DEALER_NIGHT_TARGET 桌/小时。
        本小时共享掉落额度满了就不开（tenhalf_turn 返回 drop_quota_full 时这里不触发）。
        玩家额度打满或等下一个 10 分钟间隔时 tenhalf_turn 不再 GET，所以这里自己确认有没有桌。
        """
        if not self._config.get("auto_dealer", True):
            return
        store = self.store
        client = self.client
        if store is None or client is None:
            return
        inner = str(result.get("reason") or "") if isinstance(result, dict) else ""
        now = self._now()
        if now.hour < DEALER_NIGHT_HOUR:
            target, gap_ms = DEALER_HOUR_TARGET, DEALER_GAP_DAY_MS
        else:
            target, gap_ms = DEALER_NIGHT_TARGET, DEALER_GAP_NIGHT_MS
        try:
            done = int(store.kv_get(f"dealer_hour:{now.strftime('%Y%m%d%H')}") or 0)
        except (TypeError, ValueError):
            done = 0
        if target <= 0 or done >= target:
            return
        if reason != "ok" or inner not in ("", "no_active_round", "hour_limit",
                                           "daily_limit", "join_pace"):
            return
        if now.minute < DEALER_START_MINUTE:
            return
        now_ms = self._now_ms()
        try:
            last_start = int(store.kv_get(DEALER_START_KEY) or 0)
        except (TypeError, ValueError):
            last_start = 0
        if last_start and now_ms - last_start < gap_ms:
            return
        try:
            last_try = int(store.kv_get("tenhalf:dealer_try_at") or 0)
        except (TypeError, ValueError):
            last_try = 0
        if now_ms - last_try < DEALER_RETRY_MS:
            return
        store.kv_set("tenhalf:dealer_try_at", str(now_ms))
        try:
            data = client.request("GET", "/api/portal/tenhalf")
        except Exception:
            return
        if (data.get("game") or {}).get("active"):
            return  # 有桌：这轮让玩家任务去跟
        ok, _why, out = self._run("tenhalf_dealer", tenhalf_dealer)
        if ok and isinstance(out, dict) and out.get("action") == "start":
            store.kv_set(DEALER_START_KEY, str(self._now_ms()))
            if out.get("players"):
                self._notify("HDSky 自动开庄",
                             f"已开 #{out.get('roundId')}："
                             f"{out.get('players')} 人下注，庄家 {out.get('dealerDelta')}")

    def _job_ledger(self) -> None:
        """流水入账任务。"""
        self._run("ledger", wallet.poll_ledger)

    def _job_watchdrop(self) -> None:
        """观影掉落任务：未到 8–15 分钟间隔时零 HTTP。"""
        self._run("watchdrop", claim_watchdrop)

    def _job_lucky(self) -> None:
        """奖品池快照：只读，给详情页「幸运转盘」区块用。"""
        self._run("lucky", lucky.refresh)

    def _job_summary(self) -> None:
        """每日 23:30 推送今日数据汇总。"""
        if not self._enabled or self.store is None:
            return
        self._notify("HDSky 今日数据汇总", self._summary_text())

    def _notify_times(self) -> List[Tuple[int, int]]:
        """解析配置的通知时间（HH:MM，逗号分隔），最多取 notify_count 次。"""
        raw = str(self._config.get("notify_times") or "23:30")
        try:
            count = max(1, min(int(self._config.get("notify_count") or 1), 5))
        except (TypeError, ValueError):
            count = 1
        times: List[Tuple[int, int]] = []
        for part in re.split(r"[,，;；\s]+", raw):
            match = re.match(r"^(\d{1,2}):(\d{2})$", part.strip())
            if not match:
                continue
            hour, minute = int(match.group(1)), int(match.group(2))
            if 0 <= hour < 24 and 0 <= minute < 60:
                times.append((hour, minute))
        return times[:count] or [(23, 30)]

    # ------------------------------------------------------------ 定时服务注册
    def get_service(self) -> List[Dict[str, Any]]:
        """注册 12 个定时服务；每个 interval 任务都带 start_date。"""
        if not self._enabled or self.store is None:
            return []
        from apscheduler.triggers.cron import CronTrigger
        from apscheduler.triggers.date import DateTrigger
        from apscheduler.triggers.interval import IntervalTrigger

        plan = (
            ("HdskySpin", "HDSky 免费抽奖", self._job_spin),
            ("HdskyCici", "HDSky 呲呲呲掉落", self._job_cici),
            ("HdskyRedpacket", "HDSky 红包", self._job_redpacket),
            ("HdskyHorse", "HDSky 养马日常", self._job_horse),
            ("HdskyGamedrops", "HDSky 游戏掉落", self._job_gamedrops),
            ("HdskyQuota", "HDSky 额度快照", self._job_quota),
            ("HdskyChat", "HDSky 聊天掉宝", self._job_chat),
            ("HdskyTenhalf", "HDSky 十点半", self._job_tenhalf),
            ("HdskyLedger", "HDSky 流水入账", self._job_ledger),
            ("HdskyWatchdrop", "HDSky 观影掉落", self._job_watchdrop),
            ("HdskyLucky", "HDSky 奖品池快照", self._job_lucky),
        )
        services: List[Dict[str, Any]] = [
            {
                "id": "HdskyCheckin",
                "name": "HDSky 每日签到",
                "trigger": CronTrigger(hour="7", minute="*", timezone=TZ),
                "func": self._job_checkin,
                "kwargs": {},
            },
            {
                "id": "HdskyCheckinStartup",
                "name": "HDSky 签到启动补跑",
                # 立即执行会被 APScheduler 判为「已错过」，留 10 秒余量
                "trigger": DateTrigger(run_date=datetime.now(TZ) + timedelta(seconds=10)),
                "func": self._job_checkin,
                "kwargs": {},
            },
        ]
        # 通知时间由配置决定：支持多个时间点，按 notify_count 取前几个
        for index, (hour, minute) in enumerate(self._notify_times()):
            services.append({
                "id": f"HdskyDailySummary{index}",
                "name": f"HDSky 数据汇总 {hour:02d}:{minute:02d}",
                "trigger": CronTrigger(hour=hour, minute=minute, timezone=TZ),
                "func": self._job_summary,
                "kwargs": {},
            })
        for job_id, name, func in plan:
            seconds = INTERVALS[job_id]
            services.append({
                "id": job_id,
                "name": name,
                "trigger": IntervalTrigger(seconds=seconds),
                "func": func,
                "kwargs": {"start_date": self._interval_start(job_id, seconds)},
            })
        return services

    # ------------------------------------------------------------ 详情页
    @staticmethod
    def _fmt(value: Any) -> str:
        """整数千分位显示；空值显示破折号。"""
        if value is None or value == "":
            return "—"
        try:
            return f"{int(value):,}"
        except (TypeError, ValueError):
            return str(value)

    @staticmethod
    def _signed(value: Any) -> str:
        """带符号金额：+1,234 / -123 / 0。"""
        try:
            number = int(value or 0)
        except (TypeError, ValueError):
            return "—"
        if number > 0:
            return f"+{number:,}"
        if number < 0:
            return f"-{abs(number):,}"
        return "0"

    @staticmethod
    def _metric(icon: str, title: str, value: Any, color: str = "primary",
                sub: str = "", progress: Optional[float] = None,
                cols: int = 4) -> dict:
        """一张指标卡：图标 + 数值 + 标题（+ 可选副标题与进度条）。"""
        content = [
            {"component": "div", "props": {"class": "text-h6"}, "text": f"{icon} {value}"},
            {"component": "div", "props": {"class": "text-caption text-medium-emphasis"},
             "text": title},
        ]
        if sub:
            content.append({"component": "div", "props": {"class": "text-caption"},
                            "text": sub})
        if progress is not None:
            content.append({"component": "VProgressLinear", "props": {
                "model-value": max(0, min(100, round(float(progress), 1))),
                "height": 6, "color": color, "class": "mt-2"}})
        return {"component": "VCol", "props": {"cols": 12, "md": cols}, "content": [
            {"component": "VCard", "props": {"variant": "tonal", "color": color},
             "content": [{"component": "VCardText",
                          "props": {"class": "text-center py-3"}, "content": content}]}]}

    @staticmethod
    def _heading(text: str) -> dict:
        """板块之间的小标题分隔。"""
        return {"component": "div",
                "props": {"class": "text-subtitle-2 font-weight-bold mt-2 mb-2"},
                "text": text}

    @staticmethod
    def _line(label: str, value: str, color: str = "") -> dict:
        """板块卡里的一行「标签 左 / 数值 右」。"""
        return {"component": "div",
                "props": {"class": "d-flex justify-space-between align-center py-1"},
                "content": [
                    {"component": "span",
                     "props": {"class": "text-medium-emphasis"}, "text": label},
                    {"component": "span",
                     "props": {"class": "font-weight-bold"
                                       + (f" text-{color}" if color else "")},
                     "text": value}]}

    @staticmethod
    def _bar(percent: float, color: str) -> dict:
        """板块卡里的细进度条（自动钳制 0–100）。"""
        return {"component": "VProgressLinear", "props": {
            "model-value": max(0, min(100, round(float(percent), 1))),
            "height": 6, "color": color, "class": "mt-1 mb-2"}}

    def _panel(self, icon: str, title: str, action_text: Optional[str],
               children: List[dict], action: Optional[str] = None,
               action_icon: str = "mdi-play") -> dict:
        """一张业务板块卡：标题 + 若干统计行（可选的右上角按钮已移到顶部汇总卡）。"""
        button = None
        if action:
            button = {"component": "VBtn",
                      "props": {"variant": "tonal", "size": "small",
                                "prepend-icon": action_icon},
                      "text": action_text,
                      "events": {"click": {
                          "api": f"plugin/HdskyPortal/action/{action}",
                          "method": "post"}}}
        return {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
            {"component": "VCard",
             "props": {"variant": "tonal", "class": "mb-3 h-100"},
             "content": [
                 {"component": "VCardTitle",
                  "props": {"class": "text-subtitle-1 d-flex align-center "
                                     "justify-space-between flex-wrap ga-2 py-2"},
                  "content": [{"component": "span", "text": f"{icon} {title}"}]
                             + ([button] if button else [])},
                 {"component": "VCardText",
                  "props": {"class": "pt-0 pb-2"}, "content": children},
             ]}]}

    # ------------------------------------------------------------ 视觉基元
    # 颜色全部走 Vuetify 主题变量，浅色/深色主题自动适配，不写死色值。
    ON = "rgb(var(--v-theme-on-surface))"
    ON_DIM = "rgba(var(--v-theme-on-surface),0.62)"
    ON_FAINT = "rgba(var(--v-theme-on-surface),0.42)"
    LINE = "rgba(var(--v-theme-on-surface),0.09)"
    NUM = "font-variant-numeric:tabular-nums"

    @classmethod
    def _card_style(cls, extra: str = "") -> str:
        return ("border:1px solid rgba(var(--v-theme-on-surface),0.08);"
                "border-radius:12px;" + extra)

    @classmethod
    def _bar(cls, percent: float, color: str = "primary",
             height: int = 8) -> dict:
        """常规圆角进度条：比细线看得见，比方块刻度干净。"""
        try:
            value = max(0.0, min(100.0, float(percent or 0)))
        except (TypeError, ValueError):
            value = 0.0
        return {"component": "VProgressLinear",
                "props": {"model-value": round(value, 1), "height": height,
                          "color": color, "rounded": True,
                          "style": "border-radius:99px"}}

    @classmethod
    def _kv_row(cls, label: str, value: str, color: str = "",
                strong: bool = False) -> dict:
        """一行「标签 / 数值」。"""
        return {"component": "div",
                "props": {"style": "display:flex;justify-content:space-between;"
                                    "align-items:baseline;gap:4px 12px;padding:3px 0;"
                                    "flex-wrap:wrap"},
                "content": [
                    {"component": "span",
                     "props": {"style": f"font-size:13px;color:{cls.ON_DIM}"},
                     "text": label},
                    {"component": "span",
                     "props": {"style": f"font-size:13.5px;{cls.NUM};"
                                        + (f"color:{color};" if color else "")
                                        + ("font-weight:600;" if strong else "font-weight:500;")
                                        + "margin-left:auto;text-align:right"},
                     "text": value},
                ]}

    @classmethod
    def _block(cls, title: str, primary: str, primary_color: str,
               children: List[dict], subtitle: str = "",
               action: Optional[dict] = None, extra_class: str = "") -> dict:
        """业务卡：小标题 + 右侧主数值 + 明细行。"""
        head = [{"component": "span",
                 "props": {"style": f"font-size:12px;color:{cls.ON_DIM};"
                                    "letter-spacing:0.04em"},
                 "text": title}]
        if subtitle:
            head.append({"component": "span",
                         "props": {"style": f"font-size:11.5px;color:{cls.ON_FAINT};"
                                            "margin-left:8px"},
                         "text": subtitle})
        head.append({"component": "span",
                     "props": {"style": f"margin-left:auto;font-size:21px;font-weight:600;"
                                        f"{cls.NUM};"
                                        + (f"color:{primary_color}" if primary_color else "")},
                     "text": primary})
        content = [{"component": "div",
                    "props": {"style": "display:flex;flex-wrap:wrap;align-items:baseline;"
                                        f"gap:2px 4px;padding-bottom:8px;"
                                        f"border-bottom:1px solid {cls.LINE};margin-bottom:4px"},
                    "content": head}]
        content.extend(children)
        if action:
            content.append({"component": "div", "props": {"style": "margin-top:10px"},
                            "content": [action]})
        return {"component": "VCard",
                "props": {"variant": "flat",
                          "class": f"{extra_class}".strip(),
                          "style": cls._card_style()},
                "content": [{"component": "div", "props": {"class": "pa-4"},
                             "content": content}]}

    # ------------------------------------------------------------ 详情页
    def get_page(self) -> Optional[List[dict]]:
        """详情页：账本头（含签到）+ 掉落额度 + 十点半/抽奖 + 养马 + 明细。"""
        store = self.store
        if not self._enabled or store is None:
            return None
        now = self._now()
        day = now.strftime("%Y-%m-%d")
        snap = self._kv_json("quota_snapshot")
        stats = wallet.stats(store, day)
        ledger = wallet.ledger_page(store, 60, 0)
        lucky_snap = lucky.cached(store)
        auth_state = self.auth.state() if self.auth else MISSING
        auth_text = {"OK": "已登录", "EXPIRED": "已失效",
                     "MISSING": "未配置", "UNKNOWN": "未验证"}.get(auth_state, auth_state)
        auth_color = ("success" if auth_state == OK
                      else "error" if auth_state == EXPIRED else "warning")

        # ---- 今日汇总：优先门户 todayInfo 实时数，缺失时退回本地流水统计
        pnl = stats.get("day") or {}

        def _server_or_local(key: str, local: int) -> int:
            value = snap.get(key)
            try:
                return int(value) if value is not None else local
            except (TypeError, ValueError):
                return local

        income = _server_or_local("today_income", int(pnl.get("income") or 0))
        expense = _server_or_local("today_expense", int(pnl.get("expense") or 0))
        pnl_net = _server_or_local("today_net", int(pnl.get("net") or 0))
        pnl_color = "success" if pnl_net > 0 else "error" if pnl_net < 0 else ""

        # ---- 分类汇总索引：各板块的今日次数/金额都从这里取，不再另查库
        kinds = stats.get("by_kind") or []
        kind_map = {str(item.get("kind")): item for item in kinds}
        kind_labels = {
            "gameDrop": "游戏掉落", "random_drop": "随机掉落",
            "lucky_spin_gain": "转盘奖励", "emby_silver_drop": "观影掉落",
            "tenhalf_settlement": "十点半结算", "checkin": "签到奖励",
        }

        def kind_label(item: dict) -> str:
            """服务端没给中文 label 时按 kind 兜底，避免表格里出现裸英文。"""
            raw = str(item.get("label") or "").strip()
            if raw and raw != str(item.get("kind")):
                return raw
            return kind_labels.get(str(item.get("kind")), raw or "—")

        def kcount(kind: str) -> int:
            return int((kind_map.get(kind) or {}).get("count") or 0)

        def kamount(kind: str) -> int:
            return int((kind_map.get(kind) or {}).get("amount") or 0)

        # ---- 签到
        checked_in = snap.get("checked_in")
        checkin_amount = snap.get("checkin_amount")

        # ---- 聊天/游戏掉落（2026-12 起服务端合并为共享池：同一个每小时额度，游戏掉落也吃它）
        drops_chat = snap.get("drops_chat")
        drops_game = snap.get("drops_game")
        drop_quota = snap.get("drop_quota") or {}
        drops_shared = bool(snap.get("drops_shared"))
        chat_count, chat_amount = kcount("random_drop"), kamount("random_drop")
        game_count, game_amount = kcount("gameDrop"), kamount("gameDrop")
        drop_total_count = chat_count + game_count
        drop_total_amount = chat_amount + game_amount
        try:
            hour_drop_limit = int(drop_quota.get("limit") or 0)
        except (TypeError, ValueError):
            hour_drop_limit = 0
        if hour_drop_limit <= 0:
            # 服务端没给额度对象时按老口径兜底（普通 2 次、19–24 点 3 次）
            hour_drop_limit = 3 if now.hour >= 19 else 2
        drop_remaining = drop_quota.get("remaining")
        if drop_remaining is None:
            drop_remaining = drops_chat if drops_chat is not None else drops_game

        def _used(remaining) -> int:
            """本小时已用次数 = 上限 − 剩余（剩余缺失时按 0 次算）。"""
            try:
                return max(0, hour_drop_limit - int(remaining))
            except (TypeError, ValueError):
                return 0

        hour_drop_used = _used(drop_remaining)

        # ---- 十点半
        tenhalf = stats.get("tenhalf") or {}
        wins = int(tenhalf.get("wins") or 0)
        losses = int(tenhalf.get("losses") or 0)
        tenhalf_net = int(tenhalf.get("net") or 0)
        tenhalf_count = int(store.kv_get("tenhalf_count") or 0)
        if store.kv_get("tenhalf_date") != day:
            tenhalf_count = 0
        dealer_today = int(store.kv_get(f"dealer_count:{day}") or 0)
        dealer_net = 0
        dealer_settled = 0
        try:
            dealer_since = int(now.replace(hour=0, minute=0, second=0,
                                           microsecond=0).timestamp() * 1000)
            for row in store.recent_action_logs("tenhalf_dealer", limit=200,
                                                since_ms=dealer_since):
                if row.get("status") != "PROBE":
                    continue
                try:
                    detail = json.loads(row.get("detail") or "{}")
                except (TypeError, ValueError):
                    continue
                delta = detail.get("dealerDelta")
                if isinstance(delta, (int, float)):
                    dealer_net += int(delta)
                    dealer_settled += 1
        except Exception:
            pass

        # ---- 抽奖
        free_spins = snap.get("free_spins")
        free_limit = snap.get("free_spin_limit")
        cost = lucky_snap.get("costPerSpin")
        spin_gain = kamount("lucky_spin_gain")
        # 免费次数按掉落累计解锁：当天掉落（随机 + 游戏）每满阈值得 1 次，封顶 free_limit。
        # 服务端只给剩余次数，不展示进度就看不出「0 次」是已抽完还是还没解锁。
        drop_total = snap.get("random_drop_total")
        drop_threshold = snap.get("random_drop_threshold")
        free_limit_n = int(free_limit) if isinstance(free_limit, (int, float)) and free_limit else 5
        free_earned = None
        free_next_at = None
        if (isinstance(drop_total, (int, float)) and isinstance(drop_threshold, (int, float))
                and drop_threshold > 0):
            free_earned = min(int(drop_total // drop_threshold), free_limit_n)
            if free_earned < free_limit_n:
                free_next_at = int((free_earned + 1) * drop_threshold)

        # ---- 观影掉落（日上限 2000 银元）
        watch_total = 0
        if store.kv_get("watchdrop:day") == day:
            watch_total = int(store.kv_get("watchdrop:total") or 0)
        watch_count = kcount("emby_silver_drop")
        watch_actual = kamount("emby_silver_drop")
        watch_capped = watch_total >= 2000 or watch_actual >= 2000
        watch_next = int(store.kv_get("watchdrop:next_ms") or 0)
        now_ms = self._now_ms()
        if watch_total >= 2000:
            watch_next_text = "已上限"
        elif watch_next > now_ms:
            watch_next_text = datetime.fromtimestamp(watch_next / 1000, TZ).strftime("%H:%M")
        else:
            watch_next_text = "待调度"

        # 分时收益：收入向上、支出向下（负数柱），0–12 / 12–24 两段
        by_hour = {int(item.get("hour") or 0): item for item in (stats.get("by_hour") or [])}

        def hour_chart(hours, show_legend: bool) -> dict:
            options = {
                "chart": {"type": "bar", "toolbar": {"show": False},
                          "background": "transparent",
                          "fontFamily": '"PingFang SC","Hiragino Sans GB",'
                                        '"Microsoft YaHei",system-ui,sans-serif'},
                "plotOptions": {"bar": {"columnWidth": "55%", "borderRadius": 1}},
                "dataLabels": {"enabled": False},
                "xaxis": {"categories": [f"{h}" for h in hours],
                          "labels": {"style": {"fontSize": "10px"}, "rotate": 0},
                          "axisBorder": {"show": False}, "axisTicks": {"show": False}},
                "yaxis": {"forceNiceScale": False, "tickAmount": 3,
                          "labels": {"style": {"fontSize": "10px"}}},
                "legend": {"show": show_legend, "position": "top",
                           "horizontalAlign": "right", "fontSize": "11px"},
                "colors": ["#4f8bd6", "#e2686e"],
                "grid": {"strokeDashArray": 3,
                         "borderColor": "rgba(var(--v-theme-on-surface),0.10)"},
                "tooltip": {"shared": True, "intersect": False},
                "noData": {"text": "暂无数据"},
            }
            return {"component": "VApexChart", "props": {
                "height": 176, "options": options,
                "series": [
                    {"name": "收入", "data": [int((by_hour.get(h) or {}).get("income") or 0)
                                            for h in hours]},
                    {"name": "支出", "data": [-int((by_hour.get(h) or {}).get("expense") or 0)
                                            for h in hours]},
                ]}}

        hour_has_data = any(
            int((by_hour.get(h) or {}).get("income") or 0) != 0
            or int((by_hour.get(h) or {}).get("expense") or 0) != 0
            for h in range(24))
        chart_am = hour_chart(range(0, 12), True)
        chart_pm = hour_chart(range(12, 24), False)

        # ---- 分类统计
        kind_rows = []
        for item in kinds[:12]:
            amount = int(item.get("amount") or 0)
            kind_rows.append({"component": "tr", "content": [
                {"component": "td", "text": kind_label(item)},
                {"component": "td",
                 "props": {"class": "text-right",
                           "style": f"color:{self.ON_DIM};{self.NUM}"},
                 "text": f"×{int(item.get('count') or 0)}"},
                {"component": "td",
                 "props": {"class": "text-right font-weight-bold",
                           "style": self.NUM + ";"
                                    + (f"color:rgb(var(--v-theme-success))" if amount > 0
                                       else f"color:rgb(var(--v-theme-error))" if amount < 0 else "")},
                 "text": self._signed(amount)},
            ]})
        if kind_rows:
            total_kind_amount = sum(int(i.get("amount") or 0) for i in kinds)
            kind_rows.append({"component": "tr",
                              "props": {"class": "font-weight-bold"},
                              "content": [
                                  {"component": "td", "text": "合计"},
                                  {"component": "td",
                                   "props": {"class": "text-right",
                                             "style": f"color:{self.ON_DIM};{self.NUM}"},
                                   "text": f"×{sum(int(i.get('count') or 0) for i in kinds)}"},
                                  {"component": "td",
                                   "props": {"class": "text-right",
                                             "style": self.NUM + ";"
                                                      + ("color:rgb(var(--v-theme-success))"
                                                         if total_kind_amount >= 0
                                                         else "color:rgb(var(--v-theme-error))")},
                                   "text": self._signed(total_kind_amount)},
                              ]})
        kind_table = ({"component": "VTable",
                       "props": {"density": "compact", "class": "text-body-2"},
                       "content": [
            {"component": "thead", "content": [{"component": "tr", "content": [
                {"component": "th", "text": "项目"},
                {"component": "th", "props": {"class": "text-right",
                                              "style": "width:72px"}, "text": "次数"},
                {"component": "th", "props": {"class": "text-right",
                                              "style": "width:110px"}, "text": "金额"},
            ]}]},
            {"component": "tbody", "content": kind_rows},
        ]} if kind_rows else {"component": "div",
                              "props": {"class": "text-medium-emphasis pa-2"},
                              "text": "今日暂无数据"})

        # ---- 明细流水
        ledger_rows = ledger.get("rows") or []
        ledger_total = int(ledger.get("total") or 0)
        filters = [{"kind": "", "label": "全部"}]
        seen = set()
        for item in kinds:
            kind = str(item.get("kind") or "")
            if kind and kind not in seen:
                seen.add(kind)
                filters.append({"kind": kind, "label": kind_label(item)})
        filter_buttons = []
        for item in filters[:7]:
            safe = re.sub(r"[^0-9A-Za-z_-]", "_", item["kind"])
            click = ("(function(){var k='%s';"
                     "var rows=document.querySelectorAll('#hds-ledger tbody tr');"
                     "for(var i=0;i<rows.length;i++){var tr=rows[i];"
                     "tr.style.display=(!k||tr.classList.contains('hds-kind-'+k))?'':'none';}"
                     "})()" % safe)
            filter_buttons.append({"component": "span", "props": {
                "style": "display:inline-block;cursor:pointer;padding:2px 10px;"
                         "margin:2px 6px 2px 0;border-radius:99px;font-size:12px;"
                         f"color:{self.ON_DIM};border:1px solid {self.LINE}",
                "onclick": click}, "text": item["label"]})
        ledger_trs = []
        for row in ledger_rows:
            kind = str(row.get("kind") or "")
            safe = re.sub(r"[^0-9A-Za-z_-]", "_", kind)
            amount = int(row.get("amount") or 0)
            moment = datetime.fromtimestamp(int(row.get("at_ms") or 0) / 1000, TZ)
            note = str(row.get("source") or "")
            if note == "portal":
                note = ""
            ledger_trs.append({"component": "tr",
                               "props": {"class": f"hds-kind-{safe}"},
                               "content": [
                                   {"component": "td",
                                    "props": {"class": "text-no-wrap",
                                              "style": f"color:{self.ON_DIM};{self.NUM}"},
                                    "text": moment.strftime("%m-%d %H:%M")},
                                   {"component": "td",
                                    "text": (str(row.get("label") or "").strip()
                                             or kind_labels.get(kind, kind or "—"))},
                                   {"component": "td",
                                    "props": {"class": "text-right font-weight-bold",
                                              "style": self.NUM + ";"
                                                       + ("color:rgb(var(--v-theme-success))"
                                                          if amount > 0
                                                          else "color:rgb(var(--v-theme-error))")},
                                    "text": self._signed(amount)},
                                   {"component": "td",
                                    "props": {"class": "text-caption",
                                              "style": f"color:{self.ON_FAINT}"},
                                    "text": note or "—"},
                               ]})
        ledger_table = {"component": "div", "props": {"id": "hds-ledger"}, "content": [
            {"component": "VTable",
             "props": {"density": "compact", "class": "text-body-2"},
             "content": [
                 {"component": "thead", "content": [{"component": "tr", "content": [
                     {"component": "th", "props": {"style": "width:118px"}, "text": "时间"},
                     {"component": "th", "text": "项目"},
                     {"component": "th", "props": {"class": "text-right",
                                                   "style": "width:104px"}, "text": "金额"},
                     {"component": "th", "props": {"style": "width:110px"}, "text": "备注"},
                 ]}]},
                 {"component": "tbody", "content": ledger_trs or [
                     {"component": "tr", "content": [{
                         "component": "td",
                         "props": {"colspan": 4, "class": "text-medium-emphasis"},
                         "text": "暂无流水（流水任务每 5 分钟同步一次）"}]}]},
             ]},
        ]}

        # ---- 十点半最近一局
        tenhalf_last = self._tenhalf_last_round()
        tenhalf_last_lines = []
        if tenhalf_last:
            me = tenhalf_last.get("self") or {}
            settle = tenhalf_last.get("settlement") or {}
            steps = " → ".join(str(step) for step in (tenhalf_last.get("steps") or []))
            status = str(me.get("status") or (
                "爆牌" if me.get("bust") else "停牌" if me.get("stopped") else "进行中"))
            total = settle.get("total", me.get("total")) if settle else me.get("total")
            if settle:
                delta = settle.get("delta")
                if isinstance(delta, (int, float)):
                    status = f"{status} {int(delta):+d}"
            moment = datetime.fromtimestamp(
                int(tenhalf_last.get("at_ms") or 0) / 1000, TZ)
            tenhalf_last_lines = [
                {"component": "div",
                 "props": {"style": f"font-size:11.5px;color:{self.ON_FAINT};margin-top:8px"},
                 "text": (f"最近一局 #{tenhalf_last.get('roundId')} · "
                          f"{moment.strftime('%H:%M:%S')}")},
                {"component": "div",
                 "props": {"style": "font-size:12.5px;margin-top:2px"},
                 "text": (f"{steps or '—'} · {self._fmt(total)} 点（{status}）")},
            ]

        checkin_text = ("今日已签到" if checked_in is True
                        else "今日未签到" if checked_in is False else "签到状态未知")

        horse_snap = self._kv_json("horse_snapshot")

        # ---- 今日抽奖次数：recent 与 ledger 严格按当日日期归属并去重（跨 0 点不串天）
        spins_today = lucky.spins_on_day(store, day, lucky_snap)

        # ---- 十点半小时额度
        th_hour = tenhalf_hour_count(store, now)
        th_hour_limit = tenhalf_hour_limit(now)

        # ================================================================ 组件
        def text_span(text: str, style: str = "") -> dict:
            return {"component": "span",
                    "props": {"style": style} if style else {}, "text": text}

        # ---- 手动触发反馈
        last_manual = self._kv_json("last_manual_result")
        manual_feedback = None
        if last_manual:
            labels = {"checkin": "签到", "spin": "抽奖", "cici": "呲呲呲",
                      "redpacket": "红包", "horse": "养马", "chat": "聊天掉落",
                      "tenhalf": "十点半", "watchdrop": "观影掉落",
                      "ledger": "流水同步", "quota": "额度刷新",
                      "gamedrops": "游戏掉落", "lucky": "奖品池",
                      "tenhalf_dealer": "开庄"}
            moment = datetime.fromtimestamp(
                int(last_manual.get("at_ms") or 0) / 1000, TZ).strftime("%H:%M:%S")
            label = labels.get(str(last_manual.get("action")), last_manual.get("action"))
            message = str(last_manual.get("message") or "")
            shown = message if message.startswith(str(label)) else f"{label} · {message}"
            manual_feedback = {
                "component": "div",
                "props": {"style": "font-size:11.5px;margin-top:6px;"
                                   + ("color:rgb(var(--v-theme-success))"
                                      if last_manual.get("ok")
                                      else "color:rgb(var(--v-theme-error))")},
                "text": f"上次手动：{shown} · {moment}",
            }

        # ---- 手动触发按钮
        manual_buttons = [
            self._action_btn("签到", "mdi-calendar-check", "checkin"),
            self._action_btn("聊天", "mdi-message-text", "chat"),
            self._action_btn("游戏", "mdi-gamepad-variant", "gamedrops"),
            self._action_btn("十点半", "mdi-cards-playing", "tenhalf"),
            self._action_btn("抽奖", "mdi-gift", "spin"),
            self._action_btn("观影", "mdi-movie-open", "watchdrop"),
            self._action_btn("养马", "mdi-horse", "horse"),
            self._action_btn("呲呲呲", "mdi-dice-5", "cici"),
            self._action_btn("红包", "mdi-email-open", "redpacket"),
            {"component": "VBtn", "props": {
                "variant": "text", "prepend-icon": "mdi-chart-box",
                "class": "ma-1", "size": "small",
                "style": "text-transform:none;letter-spacing:0"},
             "text": "数据汇总",
             "events": {"click": {"api": "plugin/HdskyPortal/notify/summary",
                                  "method": "post"}}},
        ]

        # ---- 签到状态：并进账本头，不单独占卡
        checkin_line = {
            "component": "div",
            "props": {"style": f"display:flex;flex-wrap:wrap;align-items:center;"
                               f"gap:4px 10px;padding:7px 0;"
                               f"border-top:1px solid {self.LINE};"
                               f"border-bottom:1px solid {self.LINE}"},
            "content": [
                {"component": "span",
                 "props": {"style": f"font-size:12px;color:{self.ON_DIM}"},
                 "text": "签到"},
                {"component": "span",
                 "props": {"style": "font-size:13px;font-weight:600;color:"
                                    + ("rgb(var(--v-theme-success))" if checked_in
                                       else "rgb(var(--v-theme-warning))")},
                 "text": checkin_text},
                {"component": "span",
                 "props": {"style": f"font-size:12px;color:{self.ON_FAINT}"},
                 "text": (f"+{self._fmt(checkin_amount)} 银元"
                          if checked_in and checkin_amount else "每天 07:00 后随机分钟")},

            ],
        }

        # ---- 账本头
        ledger_head = {
            "component": "VCard",
            "props": {"variant": "flat", "style": self._card_style()},
            "content": [{"component": "div", "props": {"class": "pa-4"},
                         "content": [
                {"component": "div",
                 "props": {"style": "display:flex;align-items:center;gap:8px;flex-wrap:wrap"},
                 "content": [
                     text_span("银元余额", f"font-size:11.5px;color:{self.ON_DIM};"
                                          "letter-spacing:0.08em"),
                     {"component": "div",
                      "props": {"style": "margin-left:auto;display:flex;align-items:center;"
                                         "gap:7px"},
                      "content": [
                          {"component": "div", "props": {
                              "style": f"width:7px;height:7px;border-radius:50%;"
                                       f"background:rgb(var(--v-theme-{auth_color}))"}},
                          text_span(f"{auth_text} · {day[5:]} · {now.strftime('%H:%M:%S')}",
                                    f"font-size:11.5px;color:{self.ON_FAINT}"),
                          {"component": "VBtn",
                           "props": {"variant": "text", "size": "x-small",
                                     "class": "ml-1", "prepend-icon": "mdi-refresh",
                                     "style": "text-transform:none;letter-spacing:0"},
                           "text": "刷新",
                           "events": {"click": {"api": "plugin/HdskyPortal/refresh",
                                                "method": "post"}}},
                      ]},
                 ]},
                {"component": "div",
                 "props": {"style": f"font-size:46px;line-height:1.1;font-weight:600;"
                                    f"{self.NUM};letter-spacing:-0.01em;margin-top:0"},
                 "text": self._fmt(snap.get("balance"))},
                {"component": "div",
                 "props": {"style": "display:flex;align-items:baseline;gap:8px 24px;"
                                    "flex-wrap:wrap;margin-top:2px"},
                 "content": [
                     {"component": "div",
                      "props": {"style": "display:flex;align-items:baseline;gap:8px"},
                      "content": [
                          text_span("今日净收益", f"font-size:12px;color:{self.ON_DIM}"),
                          text_span(self._signed(pnl_net),
                                    "font-size:25px;font-weight:600;"
                                    + (f"color:rgb(var(--v-theme-{pnl_color}));"
                                       if pnl_color else "") + self.NUM),
                      ]},
                     text_span(f"收入 +{self._fmt(income)}" if income else "收入 0",
                               "font-size:12.5px;color:rgb(var(--v-theme-success))"),
                     text_span(f"支出 -{self._fmt(expense)}" if expense else "支出 0",
                               "font-size:12.5px;color:rgb(var(--v-theme-error))"),
                 ]},
                {"component": "div", "props": {"style": "margin-top:6px"},
                 "content": [checkin_line]},
                {"component": "div",
                 "props": {"style": f"font-size:11.5px;color:{self.ON_FAINT};"
                                    "letter-spacing:0.06em;margin:10px 0 2px"},
                 "text": "手动触发"},
                {"component": "div", "props": {"class": "d-flex flex-wrap"},
                 "content": manual_buttons},
                *([manual_feedback] if manual_feedback else []),
            ]}],
        }

        # ---- 掉落额度：普通进度条，三行对齐
        def drop_row(name: str, hint: str, used_text: str, percent,
                     amount: int, color: str, note: str = "",
                     bar: bool = True) -> dict:
            """一行掉落额度；bar=False 时用空白占位，用于「明细」行保持列对齐。"""
            middle = ({"component": "div",
                       "props": {"style": "flex:1 1 200px;min-width:120px"},
                       "content": [self._bar(percent or 0, color)]}
                      if bar else
                      {"component": "div",
                       "props": {"style": "flex:1 1 40px"}})
            return {"component": "div",
                    "props": {"style": "display:flex;flex-wrap:wrap;align-items:center;"
                                        f"gap:4px 14px;padding:9px 0;"
                                        f"border-bottom:1px solid {self.LINE}"},
                    "content": [
                        {"component": "div",
                         "props": {"style": "flex:0 0 120px"}, "content": [
                            text_span(name, "font-size:13px;font-weight:500"),
                            {"component": "div",
                             "props": {"style": f"font-size:11px;color:{self.ON_FAINT};"
                                                "margin-top:1px"},
                             "text": hint}]},
                        middle,
                        {"component": "div",
                         "props": {"style": f"font-size:12.5px;color:{self.ON_DIM};"
                                            f"{self.NUM};min-width:84px;text-align:right"},
                         "text": used_text},
                        {"component": "div",
                         "props": {"style": f"font-size:14px;font-weight:600;{self.NUM};"
                                            "margin-left:16px;min-width:96px;text-align:right;"
                                            + ("color:rgb(var(--v-theme-success))"
                                               if amount > 0 else f"color:{self.ON_DIM}")},
                         "text": (self._signed(amount) + (f"  {note}" if note else ""))},
                    ]}

        # 2026-12 起服务端把聊天/游戏掉落合并成共享池：一行共用额度 + 两行明细；
        # 若服务端回到老口径（两个独立数字），仍按两行分开显示。
        if drops_shared:
            drops_hint = "聊天 + 游戏共用每小时额度 · 观影 2,000 银元"
            drop_rows = [
                drop_row("聊天 + 游戏", f"本小时共用 {hour_drop_used}/{hour_drop_limit}",
                         f"今日合计 {drop_total_count} 次",
                         hour_drop_used / max(1, hour_drop_limit) * 100,
                         drop_total_amount, "primary"),
                drop_row("　聊天掉落", "每 15 秒一句，命中即停",
                         f"今日 {chat_count} 次", 0, chat_amount, "primary",
                         bar=False),
                drop_row("　游戏掉落", "玩十点半自动触发",
                         f"今日 {game_count} 次", 0, game_amount, "primary",
                         bar=False),
            ]
        else:
            drops_hint = f"聊天/游戏各 {hour_drop_limit} 次 · 观影 2,000 银元"
            drop_rows = [
                drop_row("聊天掉落", f"本小时 {_used(drops_chat)}/{hour_drop_limit}",
                         f"今日 {chat_count} 次", 0, chat_amount, "primary",
                         bar=False),
                drop_row("游戏掉落", f"本小时 {_used(drops_game)}/{hour_drop_limit}",
                         f"今日 {game_count} 次", 0, game_amount, "primary",
                         bar=False),
            ]

        drops_card = {
            "component": "VCard",
            "props": {"variant": "flat", "style": self._card_style()},
            "content": [{"component": "div", "props": {"class": "pa-4 pb-2"},
                         "content": [
                {"component": "div",
                 "props": {"style": "display:flex;align-items:baseline;gap:10px;"
                                    "flex-wrap:wrap;margin-bottom:2px"},
                 "content": [
                     text_span("今日掉落额度", "font-size:12px;letter-spacing:0.04em"),
                     text_span(drops_hint,
                               f"font-size:11.5px;color:{self.ON_FAINT}"),
                 ]},
                *drop_rows,
                drop_row("观影掉落", f"下次 {watch_next_text}",
                         f"{self._fmt(watch_actual)}/2,000",
                         watch_actual / 2000 * 100, watch_actual,
                         "warning" if not watch_capped else "success",
                         "已上限" if watch_capped else ""),
            ]}],
        }

        # ---- 十点半
        tenhalf_card = self._block(
            "十点半对局", self._signed(tenhalf_net),
            pnl_color if tenhalf_net else "",
            [
                {"component": "div",
                 "props": {"style": f"font-size:11.5px;color:{self.ON_DIM};"
                                    "display:flex;justify-content:space-between;"
                                    "margin:6px 0 2px"},
                 "content": [text_span("本小时"),
                             text_span(f"{th_hour}/{th_hour_limit}", self.NUM)]},
                self._bar(th_hour / max(1, th_hour_limit) * 100,
                          "error" if th_hour >= th_hour_limit else "primary"),
                {"component": "div",
                 "props": {"style": f"font-size:11.5px;color:{self.ON_DIM};"
                                    "display:flex;justify-content:space-between;"
                                    "margin:8px 0 2px"},
                 "content": [text_span("今日"),
                             text_span(f"{tenhalf_count}/{DAILY_GAME_CAP}", self.NUM)]},
                self._bar(tenhalf_count / max(1, DAILY_GAME_CAP) * 100, "primary"),
                {"component": "div", "props": {"style": "height:6px"}},
                self._kv_row("战绩", f"{wins} 胜 {losses} 负 · 胜率 "
                                    f"{round(wins / (wins + losses) * 100) if wins + losses else 0}%"),
                self._kv_row("开庄", (f"{dealer_today}/{DEALER_DAILY_CAP} 桌 · "
                                     if DEALER_DAILY_CAP else f"今日 {dealer_today} 桌 · ")
                                    + f"{self._signed(dealer_net)}"
                                    + (f"（{dealer_settled} 局结算）" if dealer_settled else ""),
                             ("rgb(var(--v-theme-success))" if dealer_net > 0
                              else "rgb(var(--v-theme-error))" if dealer_net < 0 else "")),
                *tenhalf_last_lines,
                {"component": "div", "props": {"style": "margin-top:10px"}, "content": [
                    self._action_btn("开一桌当庄（100 底注）", "mdi-account-tie",
                                     "tenhalf_dealer")]},
                {"component": "div",
                 "props": {"style": f"font-size:11px;color:{self.ON_FAINT};margin-top:4px"},
                 "text": "开庄需准备 1,000 本金；玩家 5 小按 5 倍赔。只在没桌时用。"},
            ])

        # ---- 抽奖
        prize_cols = []
        for prize in (lucky_snap.get("prizes") or [])[:12]:
            prize_cols.append({"component": "VCol",
                               "props": {"cols": 4, "md": 2, "class": "pa-1"},
                               "content": [{
                                   "component": "div",
                                   "props": {"style": "text-align:center;padding:7px 4px;"
                                                      f"border:1px solid {self.LINE};"
                                                      "border-radius:8px"},
                                   "content": [
                                       {"component": "div", "props": {"style": "font-size:15px"},
                                        "text": str(prize.get("icon") or "✦")},
                                       {"component": "div",
                                        "props": {"style": f"font-size:11px;"
                                                           f"color:{self.ON_DIM};margin-top:2px"},
                                        "text": str(prize.get("label")
                                                    or prize.get("key") or "未知")},
                                   ]}]})

        bonus_rows = []
        for item in (lucky_snap.get("recent") or [])[:5]:
            summary = item.get("summary") or []
            text = " · ".join(
                f"{part.get('icon') or ''}{part.get('label') or ''}"
                for part in summary if isinstance(part, dict)) or "未中奖"
            gain = int(item.get("silverGain") or 0)
            moment = datetime.fromtimestamp(int(item.get("createdAtMs") or 0) / 1000, TZ)
            bonus_rows.append({"component": "tr", "content": [
                {"component": "td",
                 "props": {"class": "text-no-wrap",
                           "style": f"color:{self.ON_DIM}"},
                 "text": moment.strftime("%m-%d %H:%M")},
                {"component": "td", "text": text},
                {"component": "td",
                 "props": {"class": "text-right font-weight-bold",
                           "style": self.NUM + ";"
                                    + ("color:rgb(var(--v-theme-success))" if gain > 0 else "")},
                 "text": self._signed(gain)},
            ]})

        def mini_stat(label: str, value: str, color: str = "") -> dict:
            return {"component": "div", "content": [
                {"component": "div",
                 "props": {"style": f"font-size:20px;font-weight:600;{self.NUM};"
                                    + (f"color:rgb(var(--v-theme-{color}));" if color else "")},
                 "text": value},
                {"component": "div",
                 "props": {"style": f"font-size:11.5px;color:{self.ON_DIM};margin-top:1px"},
                 "text": label},
            ]}

        lucky_card = {
            "component": "VCard",
            "props": {"variant": "flat", "style": self._card_style()},
            "content": [{"component": "div", "props": {"class": "pa-4"},
                         "content": [
                {"component": "div",
                 "props": {"style": "display:flex;align-items:baseline;gap:10px;"
                                    f"flex-wrap:wrap;padding-bottom:8px;"
                                    f"border-bottom:1px solid {self.LINE};margin-bottom:10px"},
                 "content": [
                     text_span("幸运转盘", "font-size:12px;letter-spacing:0.04em"),
                     text_span(
                         (f"掉落累计每满 {self._fmt(drop_threshold)} 得 1 次免费"
                          f"（每日上限 {free_limit_n} 次）"
                          if isinstance(drop_threshold, (int, float)) and drop_threshold
                          else "掉落累计每满 2,000 得 1 次免费")
                         + (f"，用完后按 {self._fmt(cost)} 银元/次 扣" if cost
                            else "，用完后按单抽价扣银元"),
                         f"font-size:11.5px;color:{self.ON_FAINT}"),
                 ]},
                {"component": "div",
                 "props": {"style": "display:grid;grid-template-columns:repeat(4,1fr);"
                                    "gap:8px;margin-bottom:12px"},
                 "content": [
                     mini_stat("免费剩余", f"{self._fmt(free_spins)} 次",
                               "error" if not free_spins else "primary"),
                     mini_stat(
                         (f"掉落进度 · 差 {self._fmt(free_next_at - int(drop_total))} 解锁第 {free_earned + 1} 次"
                          if free_next_at else
                          f"掉落进度 · 今日已解锁 {free_earned}/{free_limit_n} 次"
                          if free_earned is not None else "掉落进度"),
                         (f"{self._fmt(drop_total)} / {self._fmt(free_next_at)}"
                          if free_next_at else
                          self._fmt(drop_total) if free_earned is not None else "—")),
                     mini_stat("今日已抽", f"{spins_today} 次"),
                     mini_stat("今日收益", self._signed(spin_gain),
                               "success" if spin_gain > 0 else ""),
                 ]},
                {"component": "div",
                 "props": {"style": f"font-size:11.5px;color:{self.ON_DIM};"
                                    "margin-bottom:2px"},
                 "text": "奖品池"},
                {"component": "VRow",
                 "content": prize_cols or [{
                     "component": "div",
                     "props": {"class": "text-medium-emphasis pa-2"},
                     "text": "奖品池暂不可用（等待下一次快照）"}]},
                {"component": "div",
                 "props": {"style": f"font-size:11.5px;color:{self.ON_DIM};"
                                    "margin-top:10px;margin-bottom:2px"},
                 "text": "最近中奖（最近 5 次）"},
                {"component": "VTable",
                 "props": {"density": "compact", "class": "text-body-2"},
                 "content": [
                     {"component": "thead", "content": [{"component": "tr", "content": [
                         {"component": "th", "props": {"style": "width:110px"}, "text": "时间"},
                         {"component": "th", "text": "结果"},
                         {"component": "th", "props": {"class": "text-right",
                                                       "style": "width:96px"},
                          "text": "银元"},
                     ]}]},
                     {"component": "tbody", "content": bonus_rows or [
                         {"component": "tr", "content": [{
                             "component": "td",
                             "props": {"colspan": 3,
                                       "class": "text-medium-emphasis"},
                             "text": "暂无中奖记录"}]}]},
                 ]},
            ]}],
        }

        # ---- 养马：文字两栏排开，训练进度条单独一行占满整宽
        if horse_snap:
            def mini_cell(label: str, value: str) -> dict:
                return {"component": "div",
                        "props": {"style": "flex:1 1 0;min-width:74px"}, "content": [
                            {"component": "div",
                             "props": {"style": f"font-size:11px;color:{self.ON_FAINT};"
                                                "white-space:nowrap"},
                             "text": label},
                            {"component": "div",
                             "props": {"style": f"font-size:17px;font-weight:600;{self.NUM};"
                                                "margin-top:2px;line-height:1.2"},
                             "text": value}]}

            training_pct = float(horse_snap.get("trainingPercent") or 0)
            horse_card = {
                "component": "VCard",
                "props": {"variant": "flat", "style": self._card_style()},
                "content": [{"component": "div",
                             "props": {"class": "pa-4"},
                             "content": [
                    {"component": "div",
                     "props": {"style": "display:flex;flex-wrap:wrap;"
                                        "align-items:baseline;gap:4px 10px"},
                     "content": [
                         text_span(f"养马 · {horse_snap.get('name') or '—'}",
                                   "font-size:12px;letter-spacing:0.04em"),
                         text_span(f"Lv.{self._fmt(horse_snap.get('level'))}",
                                   f"font-size:12px;color:{self.ON_DIM};{self.NUM}"),
                         text_span(str(horse_snap.get("stateLabel") or "—"),
                                   "font-size:12px;font-weight:600;color:"
                                   + ("rgb(var(--v-theme-error))"
                                      if horse_snap.get("status") == "dead"
                                      else "rgb(var(--v-theme-success))")),
                     ]},
                    {"component": "div",
                     "props": {"style": "display:flex;flex-wrap:wrap;"
                                        "gap:10px 14px;margin-top:10px"},
                     "content": [
                         mini_cell("体力", self._fmt(horse_snap.get("stamina"))),
                         mini_cell("心情", self._fmt(horse_snap.get("mood"))),
                         mini_cell("饱食", self._fmt(horse_snap.get("satiety"))),
                         mini_cell("今日遛马",
                                   f"{self._fmt(horse_snap.get('walkToday'))}"
                                   f"/{self._fmt(horse_snap.get('walkMax'))}"),
                         mini_cell("今日喂食",
                                   f"{self._fmt(horse_snap.get('feedToday'))}"
                                   f"/{self._fmt(horse_snap.get('feedMax'))}"),
                     ]},
                    {"component": "div",
                     "props": {"style": "margin-top:auto"}, "content": [
                         {"component": "div",
                          "props": {"style": "display:flex;justify-content:space-between;"
                                             f"align-items:baseline;"
                                             f"font-size:11.5px;color:{self.ON_DIM}"},
                          "content": [text_span("训练进度"),
                                      text_span(f"{horse_snap.get('trainingPercent') or 0}%",
                                                self.NUM)]},
                         {"component": "div", "props": {"style": "margin-top:5px"},
                          "content": [self._bar(training_pct, "warning", 9)]},
                     ]},
                    {"component": "div",
                     "props": {"style": f"font-size:11px;color:{self.ON_FAINT};"
                                        "margin-top:auto;padding-top:10px"},
                     "text": "例行任务每 15 分钟刷新；自动只喂最便宜饲料（每天 2 次）"},
                ]}],
            }
        else:
            horse_card = {
                "component": "VCard",
                "props": {"variant": "flat", "style": self._card_style()},
                "content": [{"component": "div", "props": {"class": "pa-4"},
                             "content": [{
                                 "component": "div",
                                 "props": {"style": f"font-size:12.5px;color:{self.ON_DIM}"},
                                 "text": "暂无养马数据（等待下一次例行任务或点顶部「养马」）"}]}],
            }

        # ---- 历史收益日历
        hist = daily_series(store, 200)
        months: dict = {}
        for item in hist:
            months.setdefault(item["day"][:7], []).append(item)
        months = dict(sorted(months.items())[-6:])

        month_blocks = []
        month_buttons = []
        current_month = day[:7]
        for month, items in sorted(months.items()):
            year, mon = month.split("-")
            first = datetime.strptime(items[0]["day"], "%Y-%m-%d")
            cells: list = [None] * first.weekday() + items
            while len(cells) % 7:
                cells.append(None)
            rows = []
            for i in range(0, len(cells), 7):
                tds = []
                for item in cells[i:i + 7]:
                    if not item:
                        tds.append({"component": "td", "text": ""})
                        continue
                    is_today = item["day"] == day
                    net = int(item.get("net") or 0)
                    amount_color = ("rgb(var(--v-theme-success))" if net > 0
                                    else "rgb(var(--v-theme-error))" if net < 0
                                    else self.ON_FAINT)
                    cell_style = "text-align:center;padding:4px 2px;"
                    if is_today:
                        cell_style += ("background:rgba(var(--v-theme-primary),0.10);"
                                       "border-radius:6px;")
                    tds.append({"component": "td",
                                "props": {"style": cell_style},
                                "content": [
                                    {"component": "div",
                                     "props": {"style": f"font-size:11px;color:{self.ON_DIM};"
                                                        + ("font-weight:700;" if is_today else "")},
                                     "text": str(int(item["day"][8:]))},
                                    {"component": "div",
                                     "props": {"style": f"font-size:11px;font-weight:600;"
                                                        f"color:{amount_color};{self.NUM}"},
                                     "text": self._signed(net) if item.get("has_data") else "—"},
                                ]})
                rows.append({"component": "tr", "content": tds})

            target = f"hds-month-{month}"
            click = ("(function(){var els=document.querySelectorAll('.hds-month');"
                     "for(var i=0;i<els.length;i++){els[i].style.display='none';}"
                     f"var t=document.getElementById('{target}');if(t){{t.style.display='block';}}}})()")
            month_buttons.append({"component": "VBtn",
                                  "props": {"size": "x-small", "variant": "text",
                                            "class": "ma-1",
                                            "style": "text-transform:none;letter-spacing:0",
                                            "onclick": click},
                                  "text": f"{int(mon)}月"})
            month_blocks.append({
                "component": "div",
                "props": {"id": target, "class": "hds-month",
                          "style": "" if month == current_month else "display:none"},
                "content": [
                    {"component": "div",
                     "props": {"style": f"font-size:11.5px;color:{self.ON_FAINT};"
                                        "margin-bottom:4px"},
                     "text": f"{year}年{int(mon)}月"},
                    {"component": "VTable", "props": {"density": "compact",
                                                      "class": "text-body-2"},
                     "content": [
                         {"component": "thead", "content": [{"component": "tr", "content": [
                             {"component": "th", "props": {"class": "text-center"}, "text": d}
                             for d in ("一", "二", "三", "四", "五", "六", "日")
                         ]}]},
                         {"component": "tbody", "content": rows},
                     ]},
                ]})

        calendar_card = {"component": "div",
                         "props": {"id": "hds-calendar", "style": "display:none"},
                         "content": [{
                             "component": "VCard",
                             "props": {"variant": "flat", "class": "mb-3",
                                       "style": self._card_style()},
                             "content": [{"component": "div", "props": {"class": "pa-4"},
                                          "content": [
                                 {"component": "div",
                                  "props": {"style": "display:flex;align-items:center;"
                                                     "margin-bottom:8px"},
                                  "content": [
                                      text_span("历史收益 · 按月切换，今天高亮",
                                                "font-size:12px;letter-spacing:0.04em"),
                                      {"component": "VBtn",
                                       "props": {"size": "x-small", "variant": "text",
                                                 "class": "ml-auto",
                                                 "style": "text-transform:none;letter-spacing:0",
                                                 "onclick": ("(function(){var el=document.getElementById('hds-calendar');"
                                                             "if(el){el.style.display='none';}})()")},
                                       "text": "收起"},
                                  ]},
                                 {"component": "div",
                                  "props": {"class": "mb-2"}, "content": month_buttons},
                                 {"component": "div", "content": month_blocks},
                             ]}]}]}

        # ---- 页面骨架：统一 flex 列 + 12px gap，不再用 VRow gutter 和 mb-3 叠加
        def stack(children, gap: int = 12) -> dict:
            return {"component": "div",
                    "props": {"style": f"display:flex;flex-direction:column;gap:{gap}px"},
                    "content": children}

        def pair(left, right, basis: str = "430px") -> dict:
            return {"component": "div",
                    "props": {"style": "display:flex;flex-wrap:wrap;gap:12px;"
                                       "align-items:stretch"},
                    "content": [
                        {"component": "div",
                         "props": {"style": f"flex:1 1 {basis};min-width:0;display:flex;"
                                            "flex-direction:column;gap:12px"},
                         "content": left},
                        {"component": "div",
                         "props": {"style": f"flex:1 1 {basis};min-width:0;display:flex"},
                         "content": right},
                    ]}

        # 养马填进十点半下面的空白：左列两卡纵向排布，右列抽奖撑满整列，三块底部齐平
        horse_card["props"]["style"] += ";flex:1;display:flex;flex-direction:column"
        lucky_card["props"]["style"] += ";flex:1;display:flex;flex-direction:column"
        horse_inner = horse_card["content"][0]
        horse_inner["props"]["style"] = ("padding:16px;display:flex;flex-direction:column;"
                                         "flex:1;box-sizing:border-box")
        if horse_inner["content"]:
            horse_inner["content"][-1]["props"]["style"] += ";margin-top:auto"

        def stat_card(children) -> dict:
            return {"component": "VCard",
                    "props": {"variant": "flat", "style": self._card_style() + "flex:1"},
                    "content": [{"component": "div",
                                 "props": {"style": "padding:16px;display:flex;"
                                                    "flex-direction:column;flex:1;"
                                                    "box-sizing:border-box"},
                                 "content": children}]}

        charts_card = stat_card([
            {"component": "div",
             "props": {"style": "display:flex;align-items:baseline;"
                                f"padding-bottom:6px;"
                                f"border-bottom:1px solid {self.LINE};"
                                "margin-bottom:4px"},
             "content": [
                 text_span("分时收益", "font-size:12px;letter-spacing:0.04em"),
                 text_span(f"{day[5:]} · 0–12 / 12–24 点",
                           f"margin-left:auto;font-size:11.5px;color:{self.ON_FAINT}"),
             ]},
            *(([chart_am, chart_pm]) if hour_has_data else [
                {"component": "div",
                 "props": {"style": f"font-size:12.5px;color:{self.ON_DIM};"
                                    "padding:28px 0;text-align:center"},
                 "text": "今日暂无收益流水（流水任务每 5 分钟同步一次）"},
            ]),
        ])

        kinds_card = stat_card([
            {"component": "div",
             "props": {"style": "display:flex;align-items:baseline;"
                                f"padding-bottom:6px;"
                                f"border-bottom:1px solid {self.LINE};"
                                "margin-bottom:4px"},
             "content": [
                 text_span("分类统计", "font-size:12px;letter-spacing:0.04em"),
                 text_span(day[5:],
                           f"margin-left:auto;font-size:11.5px;color:{self.ON_FAINT}"),
             ]},
            kind_table,
        ])

        section_title = {"component": "div",
                         "props": {"style": "display:flex;align-items:center;gap:8px;"
                                            "margin:6px 0"},
                         "content": [
                             text_span("明细统计", "font-size:12px;letter-spacing:0.04em"),
                             {"component": "VBtn",
                              "props": {"size": "x-small", "variant": "text",
                                        "prepend-icon": "mdi-calendar-month",
                                        "style": "text-transform:none;letter-spacing:0",
                                        "onclick": ("(function(){var el=document.getElementById('hds-calendar');"
                                                    "if(el){el.style.display=(el.style.display==='none'?'':'none');}})()")},
                              "text": "历史收益"},
                             text_span(f"共 {ledger_total:,} 条流水",
                                       f"margin-left:auto;font-size:11.5px;"
                                       f"color:{self.ON_FAINT}"),
                         ]}

        ledger_card = {"component": "VCard",
                       "props": {"variant": "flat", "style": self._card_style()},
                       "content": [{"component": "div",
                                    "props": {"class": "pa-4"},
                                    "content": [
                           {"component": "div",
                            "props": {"style": "display:flex;align-items:baseline;gap:10px;"
                                               "flex-wrap:wrap;padding-bottom:8px;"
                                               f"border-bottom:1px solid {self.LINE};"
                                               "margin-bottom:6px"},
                            "content": [
                                text_span("明细流水", "font-size:12px;letter-spacing:0.04em"),
                                text_span(f"显示最近 {len(ledger_rows)} 条",
                                          f"font-size:11.5px;color:{self.ON_FAINT}"),
                            ]},
                           {"component": "div", "props": {"class": "mb-2"},
                            "content": filter_buttons},
                           {"component": "div",
                            "props": {"style": "max-height:540px;overflow-y:auto;"
                                               "border-radius:8px"},
                            "content": [ledger_table]},
                       ]}]}

        return [stack([
            ledger_head,
            drops_card,
            pair([tenhalf_card, horse_card], [lucky_card]),
            section_title,
            calendar_card,
            pair([charts_card], [kinds_card]),
            ledger_card,
        ])]

    def _summary_text(self) -> str:
        """生成今日数据汇总（MP 通知用，纯本地数据，不发网络请求）。"""
        store = self.store
        if store is None:
            return ""
        now = self._now()
        day = now.strftime("%Y-%m-%d")
        stats = wallet.stats(store, day)
        pnl = stats.get("day") or {}
        kinds = {str(item.get("kind")): item for item in (stats.get("by_kind") or [])}

        def count(kind: str) -> int:
            return int((kinds.get(kind) or {}).get("count") or 0)

        def amount(kind: str) -> int:
            return int((kinds.get(kind) or {}).get("amount") or 0)

        snap = self._kv_json("quota_snapshot")
        lucky_snap = lucky.cached(store)
        tenhalf_count = int(store.kv_get("tenhalf_count") or 0)
        if store.kv_get("tenhalf_date") != day:
            tenhalf_count = 0
        tenhalf = stats.get("tenhalf") or {}
        wins = int(tenhalf.get("wins") or 0)
        losses = int(tenhalf.get("losses") or 0)
        net = int(tenhalf.get("net") or 0)
        checked = snap.get("checked_in")
        checkin_text = "已完成" if checked is True else "未完成" if checked is False else "未知"
        lines = [
            f"📊 HDSky 今日汇总 · {day[5:]}",
            "━━━━━━━━━━━━━━",
            f"💰 余额：{self._fmt(snap.get('balance'))} 银元",
            f"📈 收益：{self._signed(pnl.get('net'))}"
            f"（收入 {self._fmt(pnl.get('income'))} / 支出 {self._fmt(pnl.get('expense'))}）",
            f"🎁 掉落：随机 {count('random_drop')} 次 · 游戏 {count('gameDrop')} 次"
            f" · 观影 {count('emby_silver_drop')} 次",
            f"🎲 十点半：{tenhalf_count} 局 · {wins} 胜 {losses} 负 · 净 {self._signed(net)}",
        ]
        spin_gain = amount("lucky_spin_gain")
        if spin_gain or lucky_snap.get("freeSpins") is not None:
            prize = self._today_spin_prize(lucky_snap, day)
            detail = f"抽中 {prize}" if prize else f"免费 {self._fmt(lucky_snap.get('freeSpins'))} 次"
            lines.append(f"🎡 转盘：{self._signed(spin_gain)}（{detail}）")
        lines.append(f"📅 签到：{checkin_text}")
        lines.append("━━━━━━━━━━━━━━")
        lines.append(f"🕘 {now.strftime('%Y-%m-%d %H:%M')}")
        return "\n".join(lines)

    def _today_spin_prize(self, snap: dict, day: str) -> str:
        """今天抽中的奖品名（取奖品池快照的最近中奖记录），同一奖品合并次数。"""
        counts: Dict[str, int] = {}
        for item in (snap.get("recent") or []):
            if not isinstance(item, dict):
                continue
            try:
                when = datetime.fromtimestamp(int(item.get("createdAtMs") or 0) / 1000, TZ)
            except (TypeError, ValueError, OSError):
                continue
            if when.strftime("%Y-%m-%d") != day:
                continue
            names = [str(prize.get("label") or "").strip()
                     for prize in (item.get("summary") or []) if isinstance(prize, dict)]
            names = [name for name in names if name]
            if not names and item.get("silverGain") is not None:
                names = [f"银元 × {self._fmt(item.get('silverGain'))}"]
            for name in names:
                counts[name] = counts.get(name, 0) + 1
        return "、".join(name if times == 1 else f"{name} ×{times}"
                         for name, times in counts.items())

    def _tenhalf_last_round(self) -> Optional[dict]:
        """最近一局「有效」的十点半取证（PROBE 日志）。

        抢在报名截止前 join 时，第一轮 PROBE 可能只有 ``steps=['join']``、
        self 是 0 点/无牌（还没发牌）；把这种快照当成「最近一局」会显示成
        「join · 0 点（可继续要牌）」。优先取有结算的局，其次取有牌面的局。
        """
        store = self.store
        if not store:
            return None
        fallback = None
        first = None
        for row in store.recent_action_logs("tenhalf", limit=200):
            if row.get("status") != "PROBE":
                continue
            try:
                data = json.loads(row.get("detail") or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(data, dict) or not data.get("roundId"):
                continue
            data["at_ms"] = row.get("at_ms")
            if first is None:
                first = data
            settle = data.get("settlement") or {}
            me = data.get("self") or {}
            if settle.get("outcome") or settle.get("delta") is not None:
                return data
            has_hand = bool(me.get("handLabel")) and any(
                step in ("hit", "stand") for step in (data.get("steps") or []))
            if has_hand and fallback is None:
                fallback = data
        return fallback or first

    @staticmethod
    def _action_btn(text: str, icon: str, action: str) -> dict:
        """手动触发按钮：点击后由 MP 前端调用插件 API。"""
        return {
            "component": "VBtn",
            "props": {"variant": "tonal", "color": "primary", "prepend-icon": icon,
                      "class": "ma-1", "size": "small", "density": "comfortable",
                      "style": "text-transform:none;letter-spacing:0"},
            "text": text,
            "events": {"click": {"api": f"plugin/HdskyPortal/action/{action}",
                                 "method": "post"}},
        }

    def _action_table(self, limit: int = 100) -> dict:
        """动作表（时间/动作/状态/详情），状态带颜色标记。"""
        marks = {"SUCCESS": "✅ 成功", "FAILED": "❌ 失败", "DONE": "✔️ 完成",
                 "SKIPPED": "⏭️ 跳过", "PROBE": "🔍 取证", "MISS": "➖ 未掉落"}
        action_names = {"checkin": "签到", "spin": "抽奖", "cici": "呲呲呲",
                        "redpacket": "红包", "horse": "养马", "chat": "聊天",
                        "gamedrops": "游戏掉落", "tenhalf": "十点半",
                        "watchdrop": "观影掉落", "ledger": "流水同步",
                        "quota": "额度快照", "lucky": "奖品池"}
        rows = []
        store = self.store
        for row in (store.recent_logs(limit) if store else []):
            moment = datetime.fromtimestamp(row["at_ms"] / 1000, TZ)
            status = str(row["status"] or "")
            rows.append({
                "time": moment.strftime("%m-%d %H:%M:%S"),
                "action": action_names.get(str(row["action"]), str(row["action"])),
                "status": marks.get(status, status),
                "detail": str(row["detail"] or "")[:120],
            })
        return {
            "component": "VDataTable",
            "props": {
                "headers": [
                    {"title": "时间", "key": "time"},
                    {"title": "动作", "key": "action"},
                    {"title": "状态", "key": "status"},
                    {"title": "详情", "key": "detail"},
                ],
                "items": rows,
                "items-per-page": 100,
                "density": "compact",
            },
        }

    # ------------------------------------------------------------ API
    def get_api(self) -> List[Dict[str, Any]]:
        """注册状态、统计、流水、奖品池、日志、开关与手动动作 API。"""
        return [
            {"path": "/status", "endpoint": self.api_status, "methods": ["GET"],
             "auth": "bear", "summary": "HDSky 状态"},
            {"path": "/stats", "endpoint": self.api_stats, "methods": ["GET"],
             "auth": "bear", "summary": "今日收益统计"},
            {"path": "/ledger", "endpoint": self.api_ledger, "methods": ["GET"],
             "auth": "bear", "summary": "银元流水"},
            {"path": "/lucky", "endpoint": self.api_lucky, "methods": ["GET"],
             "auth": "bear", "summary": "幸运转盘奖品与记录"},
            {"path": "/logs", "endpoint": self.api_logs, "methods": ["GET"],
             "auth": "bear", "summary": "最近动作日志"},
            {"path": "/refresh", "endpoint": self.api_refresh, "methods": ["POST"],
             "auth": "bear", "summary": "刷新详情页数据"},
            {"path": "/notify/summary", "endpoint": self.api_notify_summary,
             "methods": ["POST"], "auth": "bear", "summary": "发送今日数据汇总"},
            {"path": "/switch/{name}/{state}", "endpoint": self.api_set_switch,
             "methods": ["POST"], "auth": "bear", "summary": "切换自动任务开关"},
            {"path": "/action/{name}", "endpoint": self.api_action, "methods": ["POST"],
             "auth": "bear", "summary": "手动触发动作"},
            {"path": "/prizes", "endpoint": self.api_prizes, "methods": ["GET"],
             "auth": "bear", "summary": "奖品池"},
            {"path": "/config/cookie", "endpoint": self.api_set_cookie, "methods": ["POST"],
             "auth": "bear", "summary": "保存并校验 Cookie"},
        ]

    def api_stats(self, day: str = "") -> dict:
        """按天返回收入/支出/净额、分时与分类统计。"""
        if not self._enabled or self.store is None:
            return {"success": False, "message": "插件未启用", "data": None}
        target = day or self._now().strftime("%Y-%m-%d")
        try:
            return {"success": True, "message": "ok",
                    "data": wallet.stats(self.store, target)}
        except Exception as exc:  # noqa: BLE001 - 返回给界面
            return {"success": False, "message": f"统计失败：{exc!r}", "data": None}

    def api_ledger(self, limit: int = 100, offset: int = 0) -> dict:
        """分页返回流水明细与总数。"""
        if not self._enabled or self.store is None:
            return {"success": False, "message": "插件未启用", "data": None}
        limit = max(1, min(int(limit or 100), 500))
        offset = max(0, int(offset or 0))
        return {"success": True, "message": "ok",
                "data": wallet.ledger_page(self.store, limit, offset)}

    def api_lucky(self) -> dict:
        """返回缓存的奖品池与最近中奖记录（不含 requestKey）。"""
        return {"success": True, "message": "ok",
                "data": {"lucky": lucky.cached(self.store) if self.store else {}}}

    def api_logs(self, limit: int = 100) -> dict:
        """返回最近动作日志。"""
        if not self.store:
            return {"success": False, "message": "插件未启用", "data": None}
        limit = max(1, min(int(limit or 100), 500))
        return {"success": True, "message": "ok",
                "data": {"rows": self.store.recent_logs(limit)}}

    def api_refresh(self) -> dict:
        """详情页「刷新」按钮：只回一个成功，前端收到后会重新拉取页面数据。"""
        return {"success": True, "message": "已刷新", "data": None}

    def api_notify_summary(self) -> dict:
        """手动发送一条今日数据汇总到 MP 通知渠道。"""
        if not self._enabled or self.store is None:
            return {"success": False, "message": "插件未启用", "data": None}
        if not self._config.get("notify", True):
            return {"success": False, "message": "通知开关已关闭", "data": None}
        text = self._summary_text()
        self._notify("HDSky 今日数据汇总", text)
        return {"success": True, "message": "汇总已发送", "data": {"text": text}}

    def api_set_switch(self, name: str, state: str = "on") -> dict:
        """切换自动任务开关：写回插件配置并同步内存，页面点击即生效。"""
        valid = ("checkin", "spin", "cici", "redpacket", "horse", "chat",
                 "chat_after_game", "tenhalf", "watchdrop", "notify")
        if name not in valid:
            return {"success": False, "message": f"未知开关：{name}", "data": None}
        on = str(state).lower() in ("on", "1", "true", "yes")
        config = dict(self._config or {})
        config.pop("cookie", None)  # cookie 已落 cookie.txt，不把明文写回配置
        config[name] = on
        self._config = config
        if name == "chat_after_game" and self.store is not None:
            # tenhalf 子模块只看这个 kv 标记；切换开关要立即同步，不能等下次重建
            self.store.kv_set("chat:after_game_enabled", "1" if on else "0")
        try:
            self.update_config(config)
        except Exception as exc:  # noqa: BLE001 - 返回给界面
            return {"success": False, "message": f"保存失败：{exc!r}", "data": None}
        return {"success": True,
                "message": f"{name} 已{'开启' if on else '关闭'}",
                "data": {"name": name, "on": on}}

    def api_status(self) -> dict:
        """返回鉴权、开关、余额与最近动作（不含 cookie/csrf）。"""
        if not self._enabled or self.store is None:
            return {"success": False, "message": "插件未启用", "data": None}
        snap = self._kv_json("quota_snapshot")
        data = {
            "auth": self.auth.state() if self.auth else MISSING,
            "switches": {name: self._switch_on(name)
                         for name in DEFAULT_ON + DEFAULT_OFF},
            "balance": snap.get("balance"),
            "quota": snap,
            "recent": [
                {"action": row["action"], "status": row["status"],
                 "detail": row["detail"], "at_ms": row["at_ms"]}
                for row in self.store.recent_logs(20)
            ],
        }
        return {"success": True, "message": "ok", "data": data}

    def api_action(self, name: str) -> dict:
        """手动触发一个动作；与定时任务走同一套 policy。"""
        if name not in MANUAL_ACTIONS:
            return {"success": False, "message": f"不支持的动作：{name}", "data": None}
        ok, reason, result = self._run(name, self._action_callable(name), manual=True)
        message = self._human_result(reason, result)
        if self.store is not None:
            self.store.kv_set("last_manual_result", json.dumps({
                "action": name, "ok": ok, "message": message,
                "at_ms": self._now_ms(),
            }, ensure_ascii=False))
        return {"success": ok, "message": message, "data": result}

    @staticmethod
    def _human_result(reason: str, result: Any) -> str:
        """把手动触发的结果翻成人话，页面直接展示。"""
        labels = {
            "switch_off": "开关已关闭",
            "outside_window": "不在活跃时段",
            "hour_quota": "本小时额度已用完",
            "auth_missing": "Cookie 未配置",
            "auth_expired": "Cookie 已失效",
            "auth_unknown": "Cookie 未验证",
            "circuit_open": "连续失败已熔断（20 分钟后自动重试）",
            "disabled": "插件未启用",
        }
        if reason != "ok":
            text = str(reason or "")
            if "禁言" in text:
                return "站点提示：账号已被禁言，聊天掉落暂停（解禁后自动恢复）"
            if "CSRF_REJECTED" in text:
                return "站点拒绝了这次操作（安全校验或权限限制）"
            return labels.get(reason, reason)
        detail = result if isinstance(result, dict) else {}
        inner = str(detail.get("reason") or "")
        inner_labels = {
            "daily_limit": "今日已达上限",
            "hour_limit": "本小时已达上限",
            "no_active_round": "当前没有牌桌",
            "join_closed": "报名已关闭",
            "stake_too_high": "底注过高，已跳过",
            "no_quota": "本小时共享掉落额度已用完（聊天 + 游戏共用）",
            "table_busy": "已有牌桌在开",
            "cannot_start": "开局冷却中",
            "outside_window": "还没到发放窗口",
            "pacing": "等待下一个窗口",
            "no_phrase": "没有可用话术",
            "no_horse": "还没有马",
            "dead": "马已死亡",
            "not_due": "还没到时间",
            "daily_cap": "今日已达上限",
        }
        if inner in inner_labels:
            return inner_labels[inner]
        if "dealerDelta" in detail:
            delta = detail.get("dealerDelta")
            players = detail.get("players") or 0
            sign = f"{int(delta):+d}" if isinstance(delta, (int, float)) else "未知"
            return f"开庄 #{detail.get('roundId')} · {players} 人下注 · 庄家 {sign}"
        if "spun" in detail:
            return f"抽奖 {detail.get('spun')} 次，+{detail.get('gained') or 0} 银元"
        if "claimed" in detail:
            return f"领取 {len(detail.get('claimed') or [])} 次"
        if "walked" in detail:
            return "已遛马" if detail.get("walked") else "无需遛马"
        if detail.get("games_today") is not None:
            return f"已处理，今日 {detail.get('games_today')} 局"
        return "执行成功"

    def _action_callable(self, name: str):
        """动作名 → 可执行函数（与定时任务保持一致）。"""
        mapping = {
            "checkin": actions.run_checkin,
            "spin": actions.spin_free,
            "cici": partial(actions.claim_cici, notifier=self._notify),
            "redpacket": actions.claim_redpackets,
            "horse": partial(actions.horse_daily, notifier=self._notify),
            "chat": (speech.manual_say if self._config.get("chat_after_game")
                     else lambda client, store: actions.chat_daily(
                         client, store, self._pool_or_new(store))),
            "tenhalf": tenhalf_turn,
            "tenhalf_dealer": tenhalf_dealer,
            "watchdrop": claim_watchdrop,
            "ledger": wallet.poll_ledger,
            "quota": quota.snapshot,
            "gamedrops": gamedrops.poll_drops,
            "lucky": lucky.refresh,
        }
        return mapping[name]

    def api_set_cookie(self, cookie: str = "") -> dict:
        """保存并校验 Cookie（详情页「保存并校验」按钮调用）。"""
        value = str(cookie or "").strip()
        if not value:
            return {"success": False, "message": "Cookie 不能为空", "data": None}
        try:
            write_cookie(self.get_data_path() / "cookie.txt", value)
            ok = bool(self.auth and self.auth.verify())
            state = self.auth.state() if self.auth else UNKNOWN
            return {"success": True,
                    "message": f"已保存，校验{'通过' if ok else '失败'}（{state}）",
                    "data": {"auth": state}}
        except Exception as exc:  # noqa: BLE001 - 返回给界面
            return {"success": False, "message": f"保存失败：{exc!r}", "data": None}

    def api_prizes(self) -> dict:
        """返回缓存奖品池，不发额外网络请求。"""
        prizes = self._kv_json("lucky_snapshot").get("prizes")
        return {"success": True, "message": "ok", "data": {"prizes": prizes or []}}

    # ------------------------------------------------------------ 配置表单
    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回 Vuetify 配置表单与默认值（分组 + 频率提示）。"""
        form = [{
            "component": "VForm",
            "content": [
                {"component": "VRow", "content": [
                    {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                        {"component": "VSwitch",
                         "props": {"model": "enabled", "label": "启用插件",
                                   "hint": "关闭后所有定时动作停止", "persistent-hint": True}}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                        {"component": "VSwitch",
                         "props": {"model": "notify", "label": "发送通知",
                                   "hint": "关键结果推送到 MoviePilot 通知渠道", "persistent-hint": True}}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                        {"component": "VSwitch",
                         "props": {"model": "auto_dealer", "label": "无桌自动开庄",
                                   "hint": "按小时定额开庄：0–19 点每小时 6 桌、19–24 点每小时 2 桌（与玩家局交替，约 10 分钟一组）；本小时共享掉落额度满了就停（需准备 1,000 本金）",
                                   "persistent-hint": True}}]},
                ]},
                {"component": "VRow", "content": [
                    {"component": "VCol", "props": {"cols": 12}, "content": [
                        {"component": "VTextField",
                         "props": {"model": "cookie", "label": "HDSky 门户 Cookie",
                                   "type": "password", "clearable": True,
                                   "placeholder": "浏览器登录 hdsky 门户后，F12 → Network → 任意请求的 Cookie 整段复制",
                                   "hint": "保存后写入插件数据目录 /config/plugins/HdskyPortal/cookie.txt，配置里不保留明文",
                                   "persistent-hint": True}}]},
                ]},
                {"component": "VRow", "content": [
                    {"component": "VCol", "props": {"cols": 12}, "content": [
                        {"component": "VAlert", "props": {
                            "type": "info", "variant": "tonal", "density": "compact",
                            "text": "动作开关：签到 07:00 后；其它动作 08:00–24:00；聊天每小时 2 次（19–24 点 3 次）；十点半每小时 6 局（6 组，每组 1 局玩家 + 1 桌开庄），每天最多 144 局（触发游戏掉落）、底注 100。动作开关在插件配置页切换。"}}]},
                ]},
                {"component": "VRow", "content": [
                    self._switch_col("checkin", "每日签到", "07:00 后"),
                    self._switch_col("spin", "免费抽奖", "免费次数"),
                    self._switch_col("cici", "呲呲呲掉落", "2 分钟"),
                    self._switch_col("redpacket", "红包", "3 分钟"),
                ]},
                {"component": "VRow", "content": [
                    self._switch_col("horse", "养马日常", "15 分钟"),
                    self._switch_col("chat", "聊天掉宝", "旧的窗口连发"),
                    self._switch_col("tenhalf", "十点半", "每小时 6 局"),
                    self._switch_col("watchdrop", "观影掉落", "1 分钟"),
                ]},
                {"component": "VRow", "content": [
                    self._switch_col("chat_after_game", "赛后一句话",
                                     "跟着十点半结果发，5-25 秒后一条"),
                    {"component": "VCol", "props": {"cols": 12, "md": 9}, "content": [
                        {"component": "VAlert", "props": {
                            "type": "info", "variant": "tonal", "density": "compact",
                            "text": "赛后一句话：玩家局/开庄结算后按结果（五小、10.5、爆牌、输赢）随机发一句；开庄成功时额外发邀约。首周 ≤50 条/天、≤6 条/小时，命中 2 次即停；与旧的「聊天掉宝」互斥，同时开时只跑赛后模式。"}}]},
                ]},
                {"component": "VRow", "content": [
                    {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                        {"component": "VTextField", "props": {
                            "model": "notify_times", "label": "通知时间",
                            "placeholder": "23:30",
                            "hint": "多个时间用逗号分隔，如 09:00,21:30；受下面次数限制",
                            "persistent-hint": True}}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                        {"component": "VTextField", "props": {
                            "model": "notify_count", "label": "每天最多推送次数",
                            "type": "number", "min": 1, "max": 5,
                            "hint": "1–5 次，按上面的时间顺序取前几个",
                            "persistent-hint": True}}]},
                ]},
            ],
        }]
        return form, {
            "enabled": False,
            "cookie": "",
            "checkin": True,
            "spin": True,
            "cici": True,
            "redpacket": True,
            "horse": True,
            "chat": False,
            "chat_after_game": False,
            "tenhalf": False,
            "watchdrop": True,
            "notify": True,
            "auto_dealer": True,
            "notify_times": "23:30",
            "notify_count": 1,
        }

    @staticmethod
    def _switch_col(model: str, label: str, hint: str = "") -> dict:
        """生成一个开关列（props 里只有 model，不能带静态 value）。"""
        props: Dict[str, Any] = {"model": model, "label": label}
        if hint:
            props["hint"] = hint
            props["persistent-hint"] = True
        return {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [
            {"component": "VSwitch", "props": props},
        ]}
