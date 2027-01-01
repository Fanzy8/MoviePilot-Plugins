"""猪猪（piggo.me）每日签到。

签到页 `/calendar`：未签到时顶部是「签到 · +N」按钮，点击后弹 Cloudflare Turnstile
（「正在验证…」），通过后页面变成「已签到 · +N」、累计/连续天数 +1、饲料 +N。
登录 Cookie 取 MP 站点表 / CookieCloud（sl-session 等），每次运行注入共享 Chromium；
Cookie 失效时页面会跳 /login。

站点空闲后服务端会把接口锁成 HTTP 423（「页面已锁定 · 空闲过久，请验证是你本人」）：
配置了 `piggo_password`（当前登录密码）时自动在锁屏填密码解锁再签到，没配则报 BLOCKED。
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, Optional, Tuple

from .base import ALREADY, BLOCKED, ERROR, NOAUTH, SUCCESS, SiteAdapter, SiteResult
from .cdp import CdpError, click_turnstile, open_page, turnstile_token

SIGN_URL = "https://piggo.me/calendar"
PAGE_WAIT = 200     # 等日历页渲染出签到区（WebGL 指纹在本机要算 ~2 分钟，别调小）
LOCK_WAIT = 20      # 解锁后等页面回到日历
RESULT_WAIT = 120   # 点签到后等 Turnstile 通过、页面变成「已签到」（同 OurBits：实测放行 20–90 秒，60 秒会漏）
SETTLE_SECONDS = 5  # 按钮出来后再等几秒才点：让站点启动时的推送连接/指纹上报收尾
CAPTCHA_TIMEOUT_MARK = "人机验证加载超时"  # 站点自己 30 秒没等到验证码的提示（不原地再点）
# 站点启动时会用 FingerprintJS 算 WebGL 指纹，在本机共享 Chromium 上要 ~110 秒。
# 试过用 CDP 屏蔽指纹模块（D7lr-FV6.js）让页面 4 秒加载，但站点会话与 visitorId
# 绑定，随机 visitorId 会被判未登录（NOAUTH），所以只能等它算完。
CDP_TIMEOUT = 240   # 页面加载期间主线程卡住，Runtime.evaluate 要等这么久才返回


def _text(browser: Any) -> str:
    try:
        return str(browser.eval("document.body ? document.body.innerText : ''") or "")
    except Exception:
        return ""


def _locked(browser: Any) -> bool:
    """锁屏页是否有「当前密码」输入框。"""
    try:
        return bool(browser.eval("!!document.querySelector('input[name=password]')"))
    except Exception:
        return False


def _unlock(browser: Any, password: str) -> str:
    """在空闲锁屏页填当前密码并提交；返回 ``ok`` 或失败原因短码。

    锁屏是站点的 StepUpGate 组件：``form.step-up`` 里一个 ``input[name=password]``，
    提交按钮是 ``form.step-up button[type=submit]``，文案默认是「验证并进入」而不是
    「解锁」。按按钮文案找会永远找不到，之前因此被误报成「密码可能已改」。
    """
    if not password:
        return "no-password"
    js = """(() => {
      const inp = document.querySelector('form.step-up input[name=password]')
        || document.querySelector('input[name=password]');
      if (!inp) return 'no-input';
      const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
      setter.call(inp, %s);
      inp.dispatchEvent(new Event('input', {bubbles: true}));
      inp.dispatchEvent(new Event('change', {bubbles: true}));
      const form = inp.closest('form');
      const btn = (form && form.querySelector('button[type=submit]'))
        || document.querySelector('form.step-up button[type=submit]')
        || Array.from(document.querySelectorAll('button')).find(
             x => x.type === 'submit' && /解锁|验证并进入|验证/.test(x.innerText || ''));
      if (!btn) return 'no-button';
      if (btn.disabled) return 'button-disabled';
      btn.click();
      return 'clicked';
    })()""" % json.dumps(password)
    try:
        step = browser.eval(js)
    except Exception as exc:
        return f"eval-error:{type(exc).__name__}"
    if step != "clicked":
        return str(step or "unknown")
    deadline = time.monotonic() + LOCK_WAIT
    while time.monotonic() < deadline:
        time.sleep(1)
        if not _locked(browser):
            # 锁屏组件（StepUpGate）消失即算解锁成功；不再额外要求标题含「日历」，
            # 解锁后 SPA 可能还在重渲染，标题晚一步变会造成假失败。
            return "ok"
    return "still-locked"


def _balance(text: str) -> str:
    """顶部饲料余额，如 618,139.161 饲料。"""
    match = re.search(r"饲料[^\n]*?[:：]\s*([\d,]+(?:\.\d+)?)", text or "")
    return f"{match.group(1)} 饲料" if match else ""


def _streak(text: str) -> Tuple[str, str]:
    """「累计签到 N 天，连续 N 天」。"""
    match = re.search(r"累计签到\s*(\d+)\s*天[，,]\s*连续\s*(\d+)\s*天", text or "")
    return (match.group(1), match.group(2)) if match else ("", "")


def _signed(text: str) -> bool:
    return "已签到" in (text or "")


def _logged_out(text: str) -> bool:
    return "用账号登录" in (text or "") or "输入用户名与密码" in (text or "")


def _find_sign_button(browser: Any) -> Optional[Dict[str, Any]]:
    """找「签到 · +N」按钮的屏幕坐标（排除补签/已签到）。"""
    try:
        raw = browser.eval("""(() => {
      const b = Array.from(document.querySelectorAll('button')).find(
        x => x.innerText.includes('签到') && !x.innerText.includes('补') && !x.innerText.includes('已签到'));
      if (!b) return '';
      const r = b.getBoundingClientRect();
      if (!r.width || !r.height) return '';
      return JSON.stringify({x: r.x + r.width / 2, y: r.y + r.height / 2, text: b.innerText.trim()});
    })()""")
    except Exception:
        return None
    if not raw:
        return None
    try:
        return json.loads(str(raw))
    except (TypeError, ValueError):
        return None


class PiggoSite(SiteAdapter):
    """猪猪签到（共享浏览器 + 注入 MP Cookie）。"""

    id = "piggo"
    name = "猪猪"
    domain = "piggo.me"
    order = 65
    help_text = ("Cookie 取 MP 站点表 / CookieCloud（sl-session 等），每次运行注入共享浏览器；"
                 "打开日历页点「签到」，Cloudflare Turnstile 由浏览器自动通过。"
                 "站点空闲锁屏（423）时用插件配置里的「猪猪当前密码」自动解锁。")

    def cookie_ok(self, cookie: str) -> bool:
        # 登录态靠 sl-session；jwt 是旧字段（7 月的已过期值仍留在浏览器里）
        return "sl-session=" in (cookie or "")

    def _result(self, status: str, message: str, text: str) -> SiteResult:
        total, streak = _streak(text)
        extra = f"累计 {total} 天 / 连续 {streak} 天" if total else ""
        return SiteResult(status, message, balance=_balance(text), extra=extra)

    def run(self, ctx: Any) -> SiteResult:
        timeout = float(getattr(ctx, "timeout", 0) or 60)
        options = getattr(ctx, "options", None) or {}
        password = str(options.get("piggo_password") or "").strip()
        try:
            browser, _ = open_page(SIGN_URL, timeout=max(timeout, CDP_TIMEOUT), activate=True,
                                   cookie=ctx.cookie, cookie_domain=".piggo.me")
        except CdpError as exc:
            return SiteResult(ERROR, f"打开签到页失败：{exc}")
        try:
            # 等页面渲染出「已签到」或「签到」按钮（两者出现有先后，轮询到其一为止）
            deadline = time.monotonic() + PAGE_WAIT
            text = ""
            button: Optional[Dict[str, Any]] = None
            while time.monotonic() < deadline:
                time.sleep(2)
                text = _text(browser)
                try:
                    href = str(browser.eval("location.href") or "")
                except Exception:
                    href = ""
                if _logged_out(text) or "/login" in href:
                    return SiteResult(NOAUTH, "MP 里的猪猪 Cookie 已失效，请重新登录后同步")
                if _locked(browser):
                    if not password:
                        return SiteResult(BLOCKED, "猪猪页面被站点空闲锁锁住（服务端 423）；在插件配置里填「猪猪当前密码」可自动解锁")
                    unlock_state = _unlock(browser, password)
                    if unlock_state != "ok":
                        hints = {
                            "no-input": "锁屏页没找到密码输入框（页面结构可能变了）",
                            "no-button": "锁屏页没找到提交按钮（页面结构可能变了）",
                            "button-disabled": "锁屏页提交按钮一直是禁用状态",
                            "still-locked": "填了密码仍停在锁屏页（密码不对或站点要求额外验证）",
                        }
                        hint = hints.get(unlock_state, f"解锁脚本返回 {unlock_state}")
                        return SiteResult(BLOCKED, f"猪猪空闲锁自动解锁失败：{hint}")
                    deadline = time.monotonic() + PAGE_WAIT
                    continue
                if _signed(text):
                    return self._result(ALREADY, "今日已签到", text)
                button = _find_sign_button(browser)
                if button:
                    break
            if not button:
                if not text:
                    return SiteResult(ERROR, "签到页没加载出内容")
                return SiteResult(ERROR, "没找到「签到」按钮（页面结构可能变了）")
            reward = re.search(r"\+(\d+)", str(button.get("text") or ""))
            # 按钮出来后再等几秒：站点启动时要建推送 WebSocket、上报指纹，抢在它收尾前点签到
            # 会让验证码配置推送变慢（实测同一入口 3 秒到 30 秒都有）。
            time.sleep(SETTLE_SECONDS)
            text = _text(browser)
            if _signed(text):
                return self._result(ALREADY, "今日已签到", text)
            button = _find_sign_button(browser)
            if not button:
                return SiteResult(ERROR, "签到按钮消失了（页面可能已刷新），下一轮再试")
            reward = re.search(r"\+(\d+)", str(button.get("text") or ""))

            browser.mouse("mouseMoved", button["x"], button["y"])
            browser.mouse("mousePressed", button["x"], button["y"], buttons=1, click_count=1)
            browser.mouse("mouseReleased", button["x"], button["y"], buttons=0, click_count=1)

            deadline = time.monotonic() + RESULT_WAIT
            clicked_widget = False
            while time.monotonic() < deadline:
                time.sleep(2)
                text = _text(browser)
                if _signed(text):
                    result = self._result(SUCCESS, "签到成功", text)
                    if reward:
                        result.reward = f"+{reward.group(1)} 饲料"
                    return result
                # Turnstile 挂件出现后一直「正在验证…」时点一下挂件（只点一次）
                if not clicked_widget and not turnstile_token(browser):
                    clicked_widget = click_turnstile(browser)
            if CAPTCHA_TIMEOUT_MARK in text:
                # 站点自己 30 秒没等到验证码就放弃了。**不原地再点**：每次失败都会 POST
                # captcha/fail，连续点会累积失败计数、还容易掉登录；交给 10/15/19 点的重试。
                return SiteResult(BLOCKED, "站点验证码加载超时（站点 30 秒内没等到 Turnstile），下一轮重试再来")
            # 超时带上挂件/token 状态，下次失败能分清是挂件没出来、token 没出还是页面没变
            state = "挂件未出现"
            try:
                box = str(browser.eval(
                    "(() => {const e=document.querySelector('.ts-box');if(!e)return '';"
                    "const r=e.getBoundingClientRect();"
                    "return Math.round(r.width)+'x'+Math.round(r.height);})()") or "")
                if box:
                    state = f"挂件 {box}"
            except Exception:
                pass
            state += f"、token{'有' if turnstile_token(browser) else '无'}"
            return SiteResult(BLOCKED, f"Turnstile 没过（点签到后 {RESULT_WAIT}s 页面没变成已签到；{state}）")
        except Exception as exc:
            return SiteResult(ERROR, f"共享浏览器执行失败：{type(exc).__name__}: {exc}")
        finally:
            browser.close()
