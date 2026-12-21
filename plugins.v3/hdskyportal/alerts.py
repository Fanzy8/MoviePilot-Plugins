"""连续失败告警：跨动作累计「基础设施类」失败，达阈值推一条，恢复再推一条。

为什么要有：站点整体挂掉（域名下线、接口改版、出口被拦）时，每个动作只是静默
记一条 FAILED，用户完全收不到消息（2026-12-20 旧域名下线，中断 32 小时无人知晓）。
这里用 store 里的 kv 计数，不新建调度：

- 只统计站点/网络/鉴权类失败（``INFRA_CODES``）；业务拒绝（``CSRF_REJECTED`` 禁言、
  ``QUOTA_EXCEEDED`` 额度满）不算故障，免得一次禁言就推「站点挂了」。
- 连续失败达 ``ALERT_THRESHOLD`` 次推一条；之后 ``ALERT_REPEAT_MS`` 内不重复。
- 任何动作成功一次即清零；之前推过告警的，补一条「已恢复」（含中断时长与最后错误）。
- 文案面向非程序员：错误码翻成大白话（站点连不上 / 登录失效 / 被限速…），
  时长写成「1 天 7 小时」而不是「1915 分钟」；原始异常只留在 kv 里备查。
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
_SEP = "━━━━━━━━━━━━━━"


def _int(value, default: int = 0) -> int:
    """把 kv 里的字符串安全转成整数，坏值当默认值。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _duration(ms: int) -> str:
    """毫秒时长 → 大白话（不到 1 分钟 / 45 分钟 / 3 小时 / 1 天 7 小时）。"""
    mins = max(0, int(ms)) // 60000
    if mins < 1:
        return "不到 1 分钟"
    if mins < 60:
        return f"{mins} 分钟"
    hours, rest = divmod(mins, 60)
    if hours < 24:
        return f"{hours} 小时" + (f" {rest} 分钟" if rest else "")
    days, rest_hours = divmod(hours, 24)
    return f"{days} 天" + (f" {rest_hours} 小时" if rest_hours else "")


def _human_error(code: str, detail: str) -> str:
    """把错误码 + 原始异常翻成一句大白话，原始异常不往外抛。"""
    text = str(detail or "")
    if code == "AUTH_EXPIRED":
        return "登录态失效（cookie 过期或未登录）"
    if code == "AUTH_MISSING":
        return "没有 cookie"
    if code == "RATE_LIMITED":
        return "被站点限速"
    if code == "INVALID_RESPONSE":
        return "站点返回异常（不是正常数据）"
    if code == "UNEXPECTED":
        return "插件内部异常"
    low = text.lower()
    if "connecttimeout" in low or "connection to" in low or "connect timeout" in low:
        return "站点连不上（连接超时）"
    if "read timed out" in low or "read timeout" in low:
        return "站点响应超时"
    if "connection refused" in low:
        return "站点拒绝连接"
    if "remotedisconnected" in low or "connection aborted" in low:
        return "站点中途断开连接"
    if "http 5" in low:
        return "站点服务器报错"
    if "ssl" in low or "certificate" in low:
        return "站点证书/加密连接出错"
    return "站点请求失败"


def _describe_last(raw) -> str:
    """kv 里存的最后一次失败（JSON）→ 「动作 — 大白话错误」。"""
    if not raw:
        return "—"
    try:
        info = json.loads(raw)
    except (TypeError, ValueError):
        return str(raw)[:120]
    if not isinstance(info, dict):
        return str(raw)[:120]
    action = info.get("action") or "未知动作"
    code = info.get("code") or "SERVER_ERROR"
    return f"{action} — {_human_error(code, info.get('detail', ''))}"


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
        {"action": action, "code": code, "detail": str(detail)[:200], "at_ms": now_ms},
        ensure_ascii=False))
    if streak < ALERT_THRESHOLD:
        return None
    last_sent = _int(store.kv_get(_KV_SENT))
    if last_sent and now_ms - last_sent < ALERT_REPEAT_MS:
        return None
    store.kv_set(_KV_SENT, str(now_ms))
    lines = [
        f"⚠️ HDSky 连续失败 {streak} 次",
        _SEP,
        f"已持续 {_duration(now_ms - since)}，最近一次：{action} — "
        f"{_human_error(code, detail)}",
        "站点可能暂时不可用或接口有改动；恢复后会自动通知，"
        f"{ALERT_REPEAT_MS // 3600000} 小时内不再重复提醒。",
    ]
    return "HDSky 连续失败", "\n".join(lines)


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
    lines = [
        "✅ HDSky 已恢复",
        _SEP,
        (f"中断 {_duration(now_ms - since)}（连续失败 {streak} 次）" if since
         else f"连续失败 {streak} 次后恢复"),
        f"上次错误：{_describe_last(last_raw)}",
    ]
    return "HDSky 已恢复", "\n".join(lines)
