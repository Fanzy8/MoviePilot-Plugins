"""OurBits（ourbits.club）签到。

站点签到页 `attendance.php` 带 Cloudflare Turnstile：表单里 `cf-turnstile-response`
由浏览器现场生成，`TurnstileCallback()` 一拿到 token 就自动提交。所以纯 HTTP 过不了，
必须用共享 Chromium（家宽出口 + 真实指纹 + 已登录）打开签到页，剩下的交给页面自己。

一次 run 最多开 MAX_TRIES 次页面：
1. 打开 → 等页面走到结果（签到成功 / 今天已经签到过了）；
2. 若仍停在验证环节，等 RETRY_AFTER_BLOCKED 秒再开一次。第二次同时充当「回读确认」：
   万一第一次其实已经提交成功、只是页面没刷新，第二次会直接显示「今天已经签到过了」，
   按 ALREADY 报，而不是误报 Turnstile 失败。
两次都拿不到结果才返回 BLOCKED，交给外层定时重试（10/15/19 点各一次）。
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Optional, Tuple

from .base import ALREADY, BLOCKED, ERROR, NOAUTH, SUCCESS, SiteAdapter, SiteResult
from .cdp import CdpError, click_turnstile, open_page, page_text_expr, turnstile_token

SIGN_URL = "https://ourbits.club/attendance.php"
WAIT_SECONDS = 120         # 单次页面内等 Turnstile 的最长时间（实测放行耗时 20–90 秒，60 秒会漏）
MAX_TRIES = 2              # 一共开几次签到页
RETRY_AFTER_BLOCKED = 20   # 第一次没通过后等多久再开一次


def _num(text: str) -> str:
    m = re.search(r"魔力值\s*\[使用\]\s*[:：]\s*([0-9,.]+)", text or "")
    return m.group(1) if m else ""


def _judge(text: str) -> Optional[SiteResult]:
    """按页面文案判定；返回 None 表示还停在验证环节、没有结论。"""
    if "请先登录" in text or "登录后才能" in text:
        return SiteResult(NOAUTH, "MP 里的 OurBits Cookie 已失效，请重新登录后同步")
    if "兩步驗證" in text or "两步验证" in text:
        return SiteResult(NOAUTH, "站点要求两步验证，请在浏览器里完成后再试")
    balance = _num(text)
    # 先判「已经签到」再判「签到成功」：已签到页可能同时含「签到成功」字样，
    # 反过来写会把「今天已签到」误报成本次签到成功。
    if "已经签到" in text:
        return SiteResult(ALREADY, "今天已经签到过了", balance=balance)
    if "签到成功" in text:
        m = re.search(r"这是您的第\s*(\d+)\s*次签到", text)
        days = m.group(1) if m else ""
        gain = re.search(r"本次签到获得\s*(\d+)\s*个魔力值", text)
        streak = re.search(r"已连续签到\s*(\d+)\s*天", text)
        reward = f"+{gain.group(1)} 魔力值" if gain else ""
        extra = f"连续 {streak.group(1)} 天" if streak else ""
        msg = f"第 {days} 次签到成功" if days else "签到成功"
        return SiteResult(SUCCESS, msg, reward=reward, balance=balance, extra=extra)
    return None


class OurbitsSite(SiteAdapter):
    id = "ourbits"
    name = "OurBits"
    domain = "ourbits.club"
    order = 60
    help_text = ("Cookie 取 MP 站点表 / CookieCloud 里的 ourbits_jwt，打开签到页时注入共享浏览器；"
                 "Turnstile 由浏览器现场完成并自动提交。")
    # Turnstile 由页面脚本自动提交，失败后重新打开页面比原地重试有效；
    # 但外层 _run_site 的重试对 BLOCKED 不生效（不 retryable），所以重试逻辑放在本站内部。
    retry_note = "页内重试"

    def cookie_ok(self, cookie: str) -> bool:
        # 登录态靠注入的 ourbits_jwt，没有它签到页只会跳登录
        return "ourbits_jwt=" in (cookie or "")

    def _wait_result(self, browser: Any) -> Tuple[str, str]:
        """轮询页面文本直到出现明确结论或超时，返回 (最后文本, 最后的 CDP 错误)。"""
        deadline = time.monotonic() + WAIT_SECONDS
        text = ""
        last_err = ""
        clicked = False
        while time.monotonic() < deadline:
            time.sleep(2)
            try:
                text = str(browser.eval(page_text_expr()) or "")
            except CdpError as exc:
                last_err = str(exc)
                continue
            if not text:
                continue
            if _judge(text) is not None:
                break
            # 挂件停在「正在验证…」不出 token 时点一下挂件（只点一次）
            if not clicked and not turnstile_token(browser):
                clicked = click_turnstile(browser)
        return text, last_err

    def _nudge(self, browser: Any) -> None:
        """让页面像被真人打开：模拟窗口焦点 + 鼠标移动到验证框附近。

        实测 Cloudflare Turnstile 的挑战脚本在「后台标签 / 无焦点窗口」里会卡死
        （iframe 主线程阻塞、token 永远为空）；人工在 noVNC 里打开则能正常过。
        这里补齐两个信号：Emulation.setFocusEmulationEnabled 让页面以为窗口有焦点，
        再在 .cf-turnstile 附近移动几次鼠标。失败不影响主流程。
        """
        try:
            browser.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
        except CdpError:
            pass
        pos = None
        try:
            raw = str(browser.eval(
                "(() => {const el=document.querySelector('.cf-turnstile');"
                "if(!el)return '';const r=el.getBoundingClientRect();"
                "return JSON.stringify({x:r.x+r.width/2,y:r.y+r.height/2,w:r.width,h:r.height});})()"
            ) or "")
            if raw.startswith("{"):
                pos = json.loads(raw)
        except Exception:
            pos = None
        if not pos or not pos.get("w"):
            pos = {"x": 480, "y": 420}
        for i in range(4):
            try:
                browser.send("Input.dispatchMouseEvent", {
                    "type": "mouseMoved",
                    "x": pos["x"] + (i - 1.5) * 8,
                    "y": pos["y"] + (i % 2) * 5,
                    "button": "none",
                })
            except CdpError:
                pass
            time.sleep(0.3)

    def run(self, ctx: Any) -> SiteResult:
        timeout = float(getattr(ctx, "timeout", 0) or 60)
        last_text = ""
        last_err = ""
        for attempt in range(1, MAX_TRIES + 1):
            browser = None
            try:
                # 前台标签打开：后台标签会被 Chrome 节流，Turnstile 挑战起不来
                browser, _ = open_page(SIGN_URL, timeout=timeout, activate=True,
                                       cookie=ctx.cookie, cookie_domain=".ourbits.club")
            except CdpError as exc:
                return SiteResult(ERROR, str(exc))
            try:
                self._nudge(browser)
                last_text, last_err = self._wait_result(browser)
            except CdpError as exc:
                return SiteResult(ERROR, f"浏览器执行失败：{exc}")
            finally:
                if browser is not None:
                    browser.close()

            result = _judge(last_text)
            if result is not None:
                if attempt > 1 and result.status in (SUCCESS, ALREADY):
                    note = f"第 {attempt} 次打开页面确认"
                    result.extra = f"{result.extra} · {note}" if result.extra else note
                return result

            # 还停在验证环节：等一会重开一次（第二次也充当回读确认）
            if attempt < MAX_TRIES:
                time.sleep(RETRY_AFTER_BLOCKED)

        balance = _num(last_text)
        if "cf-turnstile" in last_text or "等待签到验证程序" in last_text or "验证程序" in last_text:
            return SiteResult(
                BLOCKED,
                f"Turnstile 没通过（重开 {MAX_TRIES} 次页面仍停在验证环节），稍后自动重试或手动签一次",
                balance=balance,
            )
        hint = f"（{last_err[:80]}）" if last_err else ""
        return SiteResult(ERROR, f"未识别的签到结果：{last_text[:120]}{hint}")
