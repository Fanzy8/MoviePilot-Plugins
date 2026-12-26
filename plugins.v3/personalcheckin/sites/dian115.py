"""癫影（MADREEL，m.dian115.com）签到 + 转盘。

站点内部 API 有 browser proof：在页面里裸 fetch ``/api/portal/me`` 返回
``403 {"code":"browser_proof_required"}``，纯 HTTP 调不通；OpenAPI 又要求
「已审批开发者应用 SDK」（非会员需注册满 2 个月 + L2），普通账号拿不到。
所以这里复用共享 Chromium（已登录癫影）：页面自己完成 browser-challenge，
插件只操作 UI。

签到页 ``/me/signin``：两个卡片「普通签到」「运气签到」。点击后卡片区出现
「签到完成」并显示「余额 N · 倍率 X×」为成功；今天已签过则弹 toast「今日已签到」。
收益用「点击前后顶部积分差」计算，不依赖结果文案。

转盘页 ``/me/lottery``：5 积分/次、每日 20 次，按钮「立即抽奖」。次数文本是
``N/20 次``；点击后按钮 disabled 直到动画结束。循环到目标次数或 20 次为止。
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, List, Optional, Tuple

from .base import ALREADY, ERROR, FAIL, NOAUTH, SUCCESS, SiteAdapter, SiteResult
from .cdp import CdpBrowser, CdpError

BASE = "https://m.dian115.com"
SIGN_URL = f"{BASE}/me/signin"
LOTTERY_URL = f"{BASE}/me/lottery"

SIGN_TIMEOUT = 60          # 签到页从打开到出结果的总预算
SPIN_TIMEOUT = 240         # 转盘整段预算（20 次约 1 分钟）
SPIN_DAILY_LIMIT = 20


def _text(browser: CdpBrowser) -> str:
    try:
        return browser.eval("document.body ? document.body.innerText : ''") or ""
    except CdpError:
        return ""


def _balance(text: str) -> int:
    """顶部积分（第一个「N 积分」）。"""
    match = re.search(r"([\d,]+)\s*积分", text or "")
    if not match:
        return 0
    try:
        return int(match.group(1).replace(",", ""))
    except ValueError:
        return 0


def _stable_balance(browser: CdpBrowser, timeout: float = 15.0, hold: float = 3.0) -> int:
    """等顶部积分稳定（连续 hold 秒不变）再返回。

    签到/抽奖的积分是异步刷新的，动画期间读会拿到中间值；净收益必须等结算完成后再算。
    """
    deadline = time.monotonic() + timeout
    last = _balance(_text(browser))
    stable_since = time.monotonic()
    while time.monotonic() < deadline:
        time.sleep(1)
        current = _balance(_text(browser))
        if current != last:
            last = current
            stable_since = time.monotonic()
        elif time.monotonic() - stable_since >= hold:
            return current
    return last


def _spin_count(text: str) -> Optional[int]:
    """转盘次数 ``N/20 次``，取第一个匹配。"""
    match = re.search(r"(\d+)\s*/\s*20\s*次", text or "")
    return int(match.group(1)) if match else None


def _click(browser: CdpBrowser, needle: str) -> bool:
    """点击文本包含 needle 的第一个可用 button。"""
    try:
        return bool(browser.eval(
            "(() => {"
            "  const btn = [...document.querySelectorAll('button')]"
            f"    .find(x => (x.textContent || '').includes({needle!r}));"
            "  if (!btn || btn.disabled) return false;"
            "  btn.click();"
            "  return true;"
            "})()"
        ))
    except CdpError:
        return False


def _wait_text(browser: CdpBrowser, needles: Tuple[str, ...], timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        text = _text(browser)
        if any(item in text for item in needles):
            return True
        time.sleep(1)
    return False


def _goto(browser: CdpBrowser, url: str, wait_text: str, timeout: float = 40) -> bool:
    """同标签跳转并等待关键文案；导航瞬间 eval 会报错，忽略后轮询。"""
    try:
        browser.eval(f"location.href = {url!r}")
    except CdpError:
        pass
    return _wait_text(browser, (wait_text,), timeout)


def _reload_wait(browser: CdpBrowser, needle: str, timeout: float = 40) -> bool:
    """重载当前页并等新文档渲染出关键文案。

    癫影前端签到/转盘后不刷新顶部积分（只刷新转盘历史查询），要读动作后的
    真实余额，必须让页面重新拉一次 /api/portal/me。
    """
    try:
        browser.eval("window.__pc_old_doc = 1")
        href = browser.eval("location.href") or ""
    except CdpError:
        return False
    if not href or not href.startswith("http"):
        return False
    try:
        browser.navigate(href)
    except CdpError:
        pass
    check = (
        "(!window.__pc_old_doc) && document.readyState === 'complete'"
        " && !!document.body && document.body.innerText.indexOf("
        + json.dumps(needle) + ") >= 0"
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(1)
        try:
            if browser.eval(check):
                return True
        except CdpError:
            continue
    return False


class Dian115Site(SiteAdapter):
    """癫影签到 + 转盘（共享浏览器执行）。"""

    id = "dian115"
    name = "癫影"
    domain = "dian115.com"
    order = 45
    direct_default = True
    help_text = ("Cookie 取 MP 站点表 / CookieCloud 里的 portal_token，打开页面前注入共享浏览器；"
                 "签到与转盘在页面 UI 操作。站点内部接口有 browser proof，纯 HTTP 调不通。")


    def cookie_ok(self, cookie: str) -> bool:
        # 登录态靠注入的 portal_token
        return "portal_token=" in (cookie or "")

    def run(self, ctx: Any) -> SiteResult:
        options = getattr(ctx, "options", {}) or {}
        mode = str(options.get("dian115_sign_mode") or "normal").strip().lower()
        if mode not in ("normal", "lucky"):
            mode = "normal"
        spin_on = bool(options.get("dian115_spin", True))
        try:
            spin_times = int(options.get("dian115_spin_times") or SPIN_DAILY_LIMIT)
        except (TypeError, ValueError):
            spin_times = SPIN_DAILY_LIMIT
        spin_times = max(0, min(SPIN_DAILY_LIMIT, spin_times))

        try:
            browser = CdpBrowser(timeout=60).connect()
        except CdpError as exc:
            return SiteResult(ERROR, f"连不上共享浏览器：{exc}")
        try:
            # 先把 MP 里的 portal_token 注入浏览器 cookie 库，再开签到页
            browser.open_tab("about:blank")
            browser.set_cookies(ctx.cookie, ".dian115.com")
            browser.close_tab()
            result = self._signin(browser, mode)
            if result.status == NOAUTH:
                return result
            if spin_on and spin_times > 0:
                spin_note = self._spin(browser, spin_times)
                if spin_note:
                    result.extra = " / ".join(part for part in (result.extra, spin_note) if part)
            return result
        except CdpError as exc:
            return SiteResult(ERROR, f"共享浏览器执行失败：{exc}")
        finally:
            browser.close()

    # ------------------------------------------------------------ 签到
    def _signin(self, browser: CdpBrowser, mode: str) -> SiteResult:
        try:
            browser.open_tab(SIGN_URL)
        except CdpError as exc:
            return SiteResult(ERROR, f"打开签到页失败：{exc}")
        if not _wait_text(browser, ("每日签到", "签到完成"), timeout=30):
            return SiteResult(ERROR, "签到页没有渲染出签到区（MP 里的癫影 Cookie 可能已失效）")

        text = _text(browser)
        if "登录" in text and "每日签到" not in text:
            return SiteResult(NOAUTH, "MP 里的癫影 Cookie 已失效，请重新登录后同步")
        if "签到完成" in text:
            return SiteResult(ALREADY, "今日已签到", balance=f"{_balance(text)} 积分" if _balance(text) else "")

        before = _balance(text)
        label = "普通签到" if mode == "normal" else "运气签到"
        if not _click(browser, label):
            return SiteResult(FAIL, f"没找到「{label}」按钮（页面结构可能变了）")

        if not _wait_text(browser, ("签到完成", "今日已签到", "签到失败"), timeout=40):
            return SiteResult(ERROR, "签到结果超时（页面没有出现完成或已签到提示）")

        text = _text(browser)
        # 结果卡片直接带本次奖励和最新余额（页面顶部积分在动作后不会刷新）
        card = re.search(
            r"(?:普通签到|运气签到(?:\s*·\s*[^\s+]+)?)\s*([+-]?\d+)\s*余额\s*([\d,]+)",
            text,
        )
        award = int(card.group(1)) if card else 0
        balance = int(card.group(2).replace(",", "")) if card else 0
        if "今日已签到" in text and "签到完成" not in text:
            top = _balance(text)
            return SiteResult(ALREADY, "今日已签到",
                              balance=f"{top} 积分" if top else "")
        if "签到失败" in text:
            return SiteResult(FAIL, "站点返回签到失败")

        if not balance:
            # 兜底：刷新页面后再读顶部积分（站点前端动作后不刷新 ["me","info"]）
            _reload_wait(browser, "每日签到")
            balance = _stable_balance(browser, timeout=10, hold=2)
        delta = award if card else (balance - before if (balance and before) else 0)
        reward = f"{delta:+d} 积分" if delta else ""
        detail = "运气签到" if mode == "lucky" else "普通签到"
        # 结果区文案（运气模式有「大吉 / 倒霉」）
        match = re.search(r"运气签到\s*·\s*([^\s\n]+)", text)
        if match:
            detail = f"运气签到 · {match.group(1).strip()}"
        return SiteResult(SUCCESS, detail, reward=reward,
                          balance=f"{balance} 积分" if balance else "")

    # ------------------------------------------------------------ 转盘
    def _spin(self, browser: CdpBrowser, target: int) -> str:
        """抽转盘，返回一句摘要（失败也不影响签到结果）。"""
        if not _goto(browser, LOTTERY_URL, "立即抽奖", timeout=40):
            return "转盘页没打开"
        count = _spin_count(_text(browser))
        if count is None:
            # 次数文本（N/20 次）常比按钮晚渲染，再等一会儿
            wait_end = time.monotonic() + 20
            while time.monotonic() < wait_end:
                time.sleep(1)
                count = _spin_count(_text(browser))
                if count is not None:
                    break
        if count is None:
            return "转盘次数没识别到"
        if count >= SPIN_DAILY_LIMIT:
            return f"转盘 {count}/{SPIN_DAILY_LIMIT}（今日已满）"

        start_balance = _stable_balance(browser, timeout=8, hold=2)
        done = 0
        deadline = time.monotonic() + SPIN_TIMEOUT
        while count < min(target, SPIN_DAILY_LIMIT) and time.monotonic() < deadline:
            if not _click(browser, "立即抽奖"):
                time.sleep(1.5)
                continue
            # 等次数 +1（按钮动画期间 disabled）
            expected = count + 1
            end = time.monotonic() + 20
            advanced = False
            while time.monotonic() < end:
                time.sleep(0.8)
                now = _spin_count(_text(browser))
                if now is not None and now >= expected:
                    count = now
                    advanced = True
                    break
            if not advanced:
                break
            done += 1

        if done == 0:
            return f"转盘 {count}/{SPIN_DAILY_LIMIT}（本次未抽）"
        # 站点前端抽奖后不刷新顶部积分（只刷新「最近 12 次」），重载后再读余额
        if _reload_wait(browser, "立即抽奖", timeout=40):
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not _balance(_text(browser)):
                time.sleep(1)
        end_balance = _stable_balance(browser)
        delta = end_balance - start_balance if (start_balance and end_balance) else 0
        return f"转盘 {count}/{SPIN_DAILY_LIMIT}，本次 {done} 次，净 {delta:+d} 积分"
