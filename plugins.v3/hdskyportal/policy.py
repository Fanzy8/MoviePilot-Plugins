"""节奏与熔断：活跃窗口、鉴权门、连续失败熔断、聊天小时额度。

判定顺序（与计划第 6.4 节一致，缺一不可）：
1. 动作开关；2. 活跃窗口；3. cookie 存在且 ``auth_state == OK``；
4. 当天连续 3 次失败熔断；5. 聊天小时额度（普通 2、19–24 点 3）。
"""
from datetime import datetime
from zoneinfo import ZoneInfo

__all__ = ["Policy", "TZ", "DEFAULT_ON", "DEFAULT_OFF"]

TZ = ZoneInfo("Asia/Shanghai")

ACTIVE_START = 8
ACTIVE_END = 24
CHECKIN_START = 7
DROP_PER_HOUR = 2
DROP_PER_HOUR_PEAK = 3
PEAK_START = 19
CIRCUIT_FAILURES = 3
# 熔断不是「锁到 0 点」：最后一笔失败超过这个分钟数就放行一次试探（半开）。
# 站点侧的临时状态（比如账号被禁言、维护页）解除后，插件最迟 20 分钟自愈。
CIRCUIT_HALF_OPEN_MINUTES = 20

# 默认开关：聊天与十点半默认关（安全约束），其余默认开
DEFAULT_OFF = ("chat", "tenhalf")
DEFAULT_ON = ("checkin", "spin", "cici", "redpacket", "horse", "watchdrop")

COUNTED_STATUSES = ("SUCCESS", "MISS", "FAILED")


class Policy:
    """所有写动作的准入裁决器。"""

    def __init__(self, store, switch_provider=None, cookie_reader=None, clock=None):
        """绑定状态库、开关来源、cookie 读取器与时钟。"""
        self.store = store
        self._switch_provider = switch_provider
        self._cookie_reader = cookie_reader
        self.clock = clock or (lambda: datetime.now(TZ))

    def may(self, action: str, now: datetime) -> tuple[bool, str]:
        """判断某动作此刻是否可以执行，返回 (是否允许, 原因)。"""
        if self._switch_provider is not None and not self._switch_provider(action):
            return False, "switch_off"

        local = now.astimezone(TZ)
        hour = local.hour
        if action == "checkin":
            if hour < CHECKIN_START:
                return False, "outside_window"
        elif action not in ("chat", "tenhalf", "tenhalf_dealer") and not (ACTIVE_START <= hour < ACTIVE_END):
            # chat 与十点半不受活跃窗口限制：十点半上游随时可能开桌，错过就没有下一桌
            return False, "outside_window"

        if self._cookie_reader is not None and not self._cookie_reader():
            return False, "auth_missing"
        state = self.store.kv_get("auth_state")
        if state == "EXPIRED":
            return False, "auth_expired"
        if state != "OK":
            return False, "auth_unknown"

        if self._circuit_open(action, local):
            return False, "circuit_open"
        if action == "chat":
            limit = DROP_PER_HOUR_PEAK if hour >= PEAK_START else DROP_PER_HOUR
            if self._attempts_this_hour(action, local) >= limit:
                return False, "hour_quota"
        return True, "ok"

    def note_result(self, action: str, status: str, detail: str = "") -> None:
        """把一次执行结果写进动作日志（熔断与额度都读它）。"""
        at_ms = int(self.clock().timestamp() * 1000)
        self.store.log_action(action, status, detail, at_ms=at_ms)

    def _circuit_open(self, action: str, local: datetime) -> bool:
        """当天最近 3 条真实结果是否全是 FAILED（带半开冷却）。

        连续 3 次失败后进入熔断；但最后一笔失败距今超过
        ``CIRCUIT_HALF_OPEN_MINUTES`` 就放行一次试探，避免站点侧的临时状态
        （禁言、维护页、网络抖动）把该动作锁死到当天结束。
        """
        day_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        rows = self.store.recent_action_logs(
            action, limit=8, since_ms=int(day_start.timestamp() * 1000))
        counted = [row for row in rows if row["status"] in COUNTED_STATUSES][:3]
        if len(counted) < CIRCUIT_FAILURES:
            return False
        if not all(row["status"] == "FAILED" for row in counted):
            return False
        last_failed_ms = max(int(row["at_ms"]) for row in counted)
        now_ms = int(local.timestamp() * 1000)
        return now_ms - last_failed_ms < CIRCUIT_HALF_OPEN_MINUTES * 60 * 1000

    def _attempts_this_hour(self, action: str, local: datetime) -> int:
        """本小时已消耗的额度（chat 只算命中，MISS 不扣额度）。"""
        hour_start = local.replace(minute=0, second=0, microsecond=0)
        start_ms = int(hour_start.timestamp() * 1000)
        end_ms = start_ms + 3600 * 1000
        rows = self.store.recent_action_logs(action, limit=100, since_ms=start_ms)
        counted = ("SUCCESS",) if action == "chat" else COUNTED_STATUSES
        return sum(
            1 for row in rows
            if start_ms <= row["at_ms"] < end_ms and row["status"] in counted
        )
