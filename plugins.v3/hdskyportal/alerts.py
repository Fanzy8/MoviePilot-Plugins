"""连续失败告警：跨动作累计「基础设施类」失败，达阈值推一条，恢复再推一条。

为什么要有：站点整体挂掉（域名下线、接口改版、出口被拦）时，每个动作只是静默
记一条 FAILED，用户完全收不到消息（2026-12-20 旧域名下线，中断 32 小时无人知晓）。
这里用 store 里的 kv 计数，不新建调度：

- 只统计站点/网络/鉴权类失败（``INFRA_CODES``）；业务拒绝（``CSRF_REJECTED`` 禁言、
  ``QUOTA_EXCEEDED`` 额度满）不算故障，免得一次禁言就推「站点挂了」。
- 连续失败达 ``ALERT_THRESHOLD`` 次推一条；之后 ``ALERT_REPEAT_MS`` 内不重复。
- 任何动作成功一次即清零；之前推过告警的，补一条「已恢复」（含中断时长与最后错误）。
- 返回值是 ``(title, text)`` 或 ``None``，由调用方决定怎么发（通知开关归插件）。
"""
import json

__all__ = [
    "note_failure", "note_success",
    "ALERT_THRESHOLD", "ALERT_REPEAT_MS", "INFRA_CODES",
]

ALERT_THRESHOLD = 3
ALERT_REPEAT_MS = 6 * 3600 * 1000
# 站点/网络/鉴权类：这些失败说明「站点可能不可用」，值得打扰用户
INFRA_CODES = (
    "SERVER_ERROR", "INVALID_RESPONSE", "RATE_LIMITED",
    "AUTH_EXPIRED", "AUTH_MISSING", "UNEXPECTED",
)
_KV_STREAK = "alert:fail_streak"
_KV_SINCE = "alert:fail_since_ms"
_KV_LAST = "alert:fail_last"
_KV_SENT = "alert:sent_ms"


def _int(value, default: int = 0) -> int:
    """把 kv 里的字符串安全转成整数，坏值当默认值。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _minutes(start_ms: int, end_ms: int) -> int:
    """两个毫秒时间戳之间的分钟数，至少 1 分钟。"""
    return max(1, (end_ms - start_ms) // 60000)


def note_failure(store, now_ms: int, action: str, detail: str,
                 code: str = "SERVER_ERROR"):
    """记一次失败；达阈值且不在冷却期时返回 (title, text)，否则 None。"""
    if code not in INFRA_CODES:
        return None
    streak = _int(store.kv_get(_KV_STREAK)) + 1
    store.kv_set(_KV_STREAK, str(streak))
    since = _int(store.kv_get(_KV_SINCE)) or now_ms
    store.kv_set(_KV_SINCE, str(since))
    store.kv_set(_KV_LAST, json.dumps(
        {"action": action, "detail": str(detail)[:200], "at_ms": now_ms},
        ensure_ascii=False))
    if streak < ALERT_THRESHOLD:
        return None
    last_sent = _int(store.kv_get(_KV_SENT))
    if last_sent and now_ms - last_sent < ALERT_REPEAT_MS:
        return None
    store.kv_set(_KV_SENT, str(now_ms))
    text = (
        f"连续失败 {streak} 次（已持续约 {_minutes(since, now_ms)} 分钟）。\n"
        f"最近一次：{action} — {str(detail)[:160]}\n"
        f"可能是站点不可达或接口变更；恢复后会自动通知，"
        f"{ALERT_REPEAT_MS // 3600000} 小时内不再重复提醒。"
    )
    return "HDSky 连续失败", text


def note_success(store, now_ms: int):
    """记一次成功：清计数；此前推过告警时返回「已恢复」(title, text)。"""
    streak = _int(store.kv_get(_KV_STREAK))
    alerted = _int(store.kv_get(_KV_SENT))
    if not streak and not alerted:
        return None
    since = _int(store.kv_get(_KV_SINCE))
    last_raw = store.kv_get(_KV_LAST)
    for key in (_KV_STREAK, _KV_SINCE, _KV_LAST, _KV_SENT):
        store.kv_delete(key)
    if not alerted:
        return None
    last = "—"
    if last_raw:
        try:
            info = json.loads(last_raw)
            last = f"{info.get('action')} — {info.get('detail', '')}"[:200]
        except (TypeError, ValueError):
            last = str(last_raw)[:200]
    mins = _minutes(since, now_ms) if since else 0
    return (
        "HDSky 已恢复",
        f"连续失败 {streak} 次后恢复，中断约 {mins} 分钟。\n上次错误：{last}",
    )
