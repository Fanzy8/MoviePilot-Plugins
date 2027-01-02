"""国语视界（cnlang.org，Discuz + dsu_paulsign 每日签到）。

签到页 ``/dsu_paulsign-sign.html`` 的 ``#qiandao`` 表单带 Cloudflare Turnstile
（``cf-turnstile-response`` 由浏览器现场生成），``qiandao_submit()`` 校验 token 后
提交，纯 HTTP 过不了 → 走共享 Chromium。登录 Cookie 取 MP 站点表 / CookieCloud
（``3rir_2132_auth`` 等），每次运行注入。

判定不依赖提交后的结果页文案：提交完页面回到签到页，出现「您今天已经签到过了」
且「上次签到时间」是今天 = 本次签到成功；一进页面就是这个状态 = 今日已签到。
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Tuple

from .base import ALREADY, BLOCKED, ERROR, NOAUTH, SUCCESS, SiteAdapter, SiteResult
from .cdp import CdpError, click_turnstile, open_page, turnstile_token

SIGN_URL = "https://cnlang.org/dsu_paulsign-sign.html"
PAGE_WAIT = 30        # 等签到页渲染出表单 / 已签到提示
TOKEN_WAIT = 90       # 等 Turnstile 出 token（放行耗时不定，同 OurBits 口径）
RESULT_WAIT = 45      # 提交后等页面回到已签到状态
TZ = timezone(timedelta(hours=8))
DEFAULT_SAY = "每日签到"
SIGNED_MARK = "您今天已经签到过了"
FORM_JS = "!!document.getElementById('qiandao')"
# 挂件卡在「正在验证…」时点它的位置：外层 #cf-turnstile-box-sign 宽 730，
# 真正的挂件是里面第一个 div（300×65）。
WIDGET_SELECTORS: Tuple[str, ...] = ("#cf-turnstile-box-sign > div",)


def _text(browser: Any) -> str:
    try:
        return str(browser.eval("document.body ? document.body.innerText : ''") or "")
    except Exception:
        return ""


def _logged_in(browser: Any, text: str) -> bool:
    """页头有用户名链接 ``a.vwmy`` 才算登录态还在；页面还没渲染完时按登录态算（别误报未登录）。"""
    if "退出" in (text or ""):
        return True
    try:
        if browser.eval("!!document.querySelector('a.vwmy')"):
            return True
    except Exception:
        return True
    # 没找到用户名链接时，只有页面明确出现登录入口才判未登录
    return not any(mark in (text or "") for mark in ("立即登录", "请登录", "您需要登录", "用户名", "输入密码"))


def _parse(text: str) -> Dict[str, str]:
    """从已签到页抽统计信息。"""
    flat = re.sub(r"\s+", " ", text or "")
    out: Dict[str, str] = {}
    m = re.search(r"累计已签到[:：]\s*(\d+)\s*天", flat)
    if m:
        out["total"] = m.group(1)
    m = re.search(r"本月已累计签到[:：]\s*(\d+)\s*天", flat)
    if m:
        out["month"] = m.group(1)
    m = re.search(r"上次签到时间[:：]\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2})", flat)
    if m:
        out["last"] = m.group(1)
    m = re.search(r"上次获得的奖励为[:：]\s*大洋\s*([\d,.]+)", flat)
    if m:
        out["reward"] = m.group(1).rstrip(".")
    m = re.search(r"目前的等级[:：]\s*(\[[^\]]+\][^\s,，]*)", flat)
    if m:
        out["level"] = m.group(1)
    return out


class CnlangSite(SiteAdapter):
    """国语视界每日签到（共享浏览器 + 注入 CookieCloud / MP 站点表 Cookie）。"""

    id = "cnlang"
    name = "国语视界"
    domain = "cnlang.org"
    order = 70
    help_text = ("Cookie 取 MP 站点表 / CookieCloud 的 cnlang.org（3rir_2132_auth 等），"
                 "每次运行注入共享浏览器；签到表单带 Turnstile，由浏览器现场通过后提交。")

    def cookie_ok(self, cookie: str) -> bool:
        return "3rir_2132_auth=" in (cookie or "")

    def _signed_result(self, text: str, fresh: bool) -> SiteResult:
        info = _parse(text)
        extra = []
        if info.get("total"):
            extra.append(f"累计 {info['total']} 天")
        if info.get("month"):
            extra.append(f"本月 {info['month']} 天")
        if info.get("level"):
            extra.append(info["level"])
        reward = f"+{info['reward']} 大洋" if (fresh and info.get("reward")) else ""
        if not fresh:
            return SiteResult(ALREADY, "今日已签到", extra=" · ".join(extra))
        today = datetime.now(TZ).strftime("%Y-%m-%d")
        last = info.get("last", "")
        if last and not last.startswith(today):
            return SiteResult(ERROR, f"提交后签到页仍显示上次签到 {last}，没确认到今天的签到",
                              extra=" · ".join(extra))
        return SiteResult(SUCCESS, "签到成功", reward=reward, extra=" · ".join(extra))

    def _fill_and_submit(self, browser: Any, say: str) -> str:
        """填表（心情开心 / 自己填写 / 留言）并提交；返回 ``submitted`` 或失败短码。"""
        js = """(() => {
          const f = document.getElementById('qiandao');
          if (!f) return 'no-form';
          const mood = f.querySelector('input[name=qdxq][value=kx]');
          if (mood) mood.checked = true;
          const mode = f.querySelector('input[name=qdmode][value="1"]');
          if (mode) mode.checked = true;
          const say = f.querySelector('input[name=todaysay]');
          if (!say) return 'no-say';
          const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
          setter.call(say, %s);
          say.dispatchEvent(new Event('input', {bubbles: true}));
          const tok = f.querySelector('input[name="cf-turnstile-response"]');
          if (!tok || !tok.value) return 'no-token';
          if (typeof qiandao_submit === 'function') qiandao_submit();
          else f.submit();
          return 'submitted';
        })()""" % json.dumps(say)
        try:
            return str(browser.eval(js) or "unknown")
        except CdpError as exc:
            return f"eval-error:{exc}"

    def run(self, ctx: Any) -> SiteResult:
        timeout = float(getattr(ctx, "timeout", 0) or 60)
        options = getattr(ctx, "options", None) or {}
        say = str(options.get("cnlang_say") or "").strip() or DEFAULT_SAY
        try:
            browser, _ = open_page(SIGN_URL, timeout=max(timeout, 90), activate=True,
                                   cookie=ctx.cookie, cookie_domain=".cnlang.org")
        except CdpError as exc:
            return SiteResult(ERROR, f"打开签到页失败：{exc}")
        try:
            # 1) 等页面就绪：已签到提示 / 签到表单 / 未登录
            deadline = time.monotonic() + PAGE_WAIT
            text = ""
            has_form = False
            while time.monotonic() < deadline:
                time.sleep(1.5)
                text = _text(browser)
                if "每日签到" not in text:
                    continue
                if not _logged_in(browser, text):
                    return SiteResult(NOAUTH, "Cookie 已失效（页面显示登录入口），请重新登录后同步 CookieCloud")
                if SIGNED_MARK in text:
                    return self._signed_result(text, fresh=False)
                try:
                    has_form = bool(browser.eval(FORM_JS))
                except CdpError:
                    has_form = False
                if has_form:
                    break
            if not has_form:
                return SiteResult(ERROR, f"签到页没等到签到表单：{text[:100]}")

            # 2) 等 Turnstile token；挂件卡住就点一下（只点一次）
            token = ""
            clicked = False
            start = time.monotonic()
            deadline = start + TOKEN_WAIT
            while time.monotonic() < deadline:
                token = turnstile_token(browser)
                if token:
                    break
                if not clicked and time.monotonic() - start > 8:
                    clicked = click_turnstile(browser, WIDGET_SELECTORS)
                time.sleep(1.5)
            if not token:
                return SiteResult(BLOCKED, f"Turnstile 没出 token（等 {TOKEN_WAIT}s），稍后自动重试")

            # 3) 填表并提交
            step = self._fill_and_submit(browser, say)
            if step != "submitted":
                return SiteResult(BLOCKED, f"提交签到表单失败（{step}），稍后自动重试")

            # 4) 等页面回到已签到状态
            deadline = time.monotonic() + RESULT_WAIT
            while time.monotonic() < deadline:
                time.sleep(2)
                text = _text(browser)
                if SIGNED_MARK in text:
                    return self._signed_result(text, fresh=True)
            return SiteResult(ERROR, f"提交后 {RESULT_WAIT}s 没读到已签到状态，稍后自动重试")
        except CdpError as exc:
            return SiteResult(ERROR, f"共享浏览器执行失败：{exc}")
        finally:
            browser.close()
