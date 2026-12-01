import json
import random
import re
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from html import unescape
from typing import Any, Dict, List, Optional, Tuple

import requests
import urllib3
from apscheduler.triggers.cron import CronTrigger
from urllib3.exceptions import InsecureRequestWarning

from app.core.event import Event, eventmanager
from app.db.site_oper import SiteOper
from app.log import logger
from app.plugins import _PluginBase
from app.schemas import NotificationType
from app.schemas.types import EventType

urllib3.disable_warnings(InsecureRequestWarning)


class BaoziLottery(_PluginBase):
    """Baozi 幸运大转盘自动抽奖（自维护版）。

    多站点扩展点（当前只实现包子PT p.t-baozi.cc）：
      - 站点端点集中在 SPIN_URL / REFERER / RECORDS_URL / SITE_DOMAIN 四个常量，
        新增站点时按站点抽出一组端点即可；
      - 奖品池解析（__parse_prizes）、抽奖结果解析（__parse_prize_text）、
        记录接口（__fetch_winning_records）需要按站点分别实现；
      - 配置项 cookie 目前是单站点字段，多站点时改成 {site_id: cookie} 并加站点选择器。
    """
    plugin_name = "Baozi自动抽奖助手"
    plugin_desc = "定时自动抽奖（当前支持包子PT幸运大转盘）：抽中 VIP 也继续抽，带实时进度、今日/累计战报与手动控制。"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.1.2"
    plugin_author = "Fanzy8"
    author_url = "https://github.com/Fanzy8"
    plugin_config_prefix = "baozilottery_"
    plugin_order = 30
    auth_level = 1

    SPIN_URL = "https://p.t-baozi.cc/plugin/lucky-draw-bulk"
    REFERER = "https://p.t-baozi.cc/plugin/lucky-draw"
    RECORDS_URL = "https://p.t-baozi.cc/plugin/lucky-draw/winning-records"
    SITE_DOMAIN = "p.t-baozi.cc"
    MAX_HISTORY = 30
    COST_PER_SPIN = 2000
    TASK_STALE_SECONDS = 300
    INFO_CACHE_SECONDS = 60

    _enabled = False
    _cookie = ""
    _target_count = 2000
    _cron = "10 2 * * *"
    _notify = True
    _run_once = False
    _lock = threading.Lock()

    def init_plugin(self, config: dict = None):
        config = config or {}
        site_cookie = self.__get_site_cookie()
        self._enabled = bool(config.get("enabled", False))
        self._cookie = (config.get("cookie") or site_cookie or "").strip()
        self._target_count = self.__safe_int(config.get("target_count"), 2000, min_value=1)
        self._cron = (config.get("cron") or "10 2 * * *").strip()
        self._notify = bool(config.get("notify", True))
        self._run_once = bool(config.get("run_once", False))
        logger.info(
            f"Baozi 自动抽奖助手初始化完成：enabled={self._enabled}, "
            f"target_count={self._target_count}, cron={self._cron}, notify={self._notify}"
        )
        if self._run_once:
            self._run_once = False
            self.update_config({
                "enabled": self._enabled,
                "cookie": self._cookie,
                "target_count": self._target_count,
                "cron": self._cron,
                "notify": self._notify,
                "run_once": False
            })
            logger.info("收到配置页立即运行请求，后台启动抽奖任务")
            self.__set_last_manual("配置页立即运行", True, "任务已在后台启动")
            threading.Thread(target=self.run_lottery_task, daemon=True).start()

    def stop_service(self):
        pass

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return [
            {
                "cmd": "/bzcj",
                "event": EventType.PluginAction,
                "desc": "执行Baozi抽奖，可指定次数 /bzcj 10",
                "category": "抽奖",
                "data": {"action": "baozi_lottery"}
            }
        ]

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {
                "path": "/run",
                "endpoint": self.run_api,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "立即执行 Baozi 抽奖",
                "description": "按当前插件配置的目标次数在后台启动一次抽奖任务，立即返回。"
            },
            {
                "path": "/run/{count}",
                "endpoint": self.run_count_api,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "按指定次数立即抽奖",
                "description": "按指定次数（10 的整数倍）在后台启动抽奖任务，立即返回。"
            },
            {
                "path": "/stop",
                "endpoint": self.stop_api,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "停止抽奖任务",
                "description": "请求当前抽奖任务在当前批次结束后停止。"
            },
            {
                "path": "/refresh",
                "endpoint": self.refresh_api,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "刷新抽奖信息",
                "description": "清空抽奖信息缓存，前端随后重新拉取详情页。"
            }
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        if not self._enabled or not self._cron:
            return []
        try:
            trigger = CronTrigger.from_crontab(self._cron)
        except ValueError:
            logger.warn("Baozi 自动抽奖助手 Cron 配置无效，定时服务未注册")
            return []
        return [
            {
                "id": "BaoziLottery",
                "name": "Baozi自动抽奖",
                "trigger": trigger,
                "func": self.run_lottery_task,
                "kwargs": {}
            }
        ]

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        site_cookie = self.__get_site_cookie()
        cookie_value = self._cookie or site_cookie or ""
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "enabled", "label": "启用插件", "hint": "关闭后定时任务不再执行"}
                                    }
                                ]
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "notify", "label": "发送通知", "hint": "任务结束后推送汇总"}
                                    }
                                ]
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VBtn",
                                        "props": {
                                            "color": "primary",
                                            "variant": "tonal",
                                            "prepend-icon": "mdi-play",
                                            "block": True
                                        },
                                        "text": "立即执行一次（后台）",
                                        "events": {
                                            "click": {
                                                "api": "plugin/BaoziLottery/run",
                                                "method": "post"
                                            }
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "target_count",
                                            "label": "每日目标总次数(10的整数倍)",
                                            "type": "number",
                                            "min": 10,
                                            "hint": "定时任务每次跑多少抽；详情页可手动临时抽"
                                        }
                                    }
                                ]
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VCronField",
                                        "props": {
                                            "model": "cron",
                                            "label": "执行周期",
                                            "placeholder": "5位 Cron 表达式，例如 10 2 * * *"
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "cookie",
                                            "label": "Baozi Cookie",
                                            "rows": 3,
                                            "placeholder": "填写包含 c_secure_pass 的完整 Cookie",
                                            "hint": "留空时读取站点管理中的 Baozi Cookie；填写后仅本插件使用，不会修改站点 Cookie"
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "div",
                                        "props": {"class": "text-caption text-medium-emphasis"},
                                        "text": "运行进度、今日战报与手动抽奖按钮在插件详情页（点插件卡片）里。"
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ], {
            "enabled": self._enabled,
            "cookie": cookie_value,
            "target_count": self._target_count,
            "cron": self._cron,
            "notify": self._notify,
            "run_once": False
        }

    # ------------------------------------------------------------------ 详情页

    def get_page(self) -> List[dict]:
        records = self.__get_records()
        for record in records:
            record["status_text"] = record.get("status_text") or self.__status_text(record.get("status"))

        info = self.__fetch_lottery_info()
        site_records, site_total = self.__fetch_winning_records(limit=20)
        task_state = self.__get_task_state()
        today_stats = self.__build_today_stats(records)
        total_stats = self.__build_total_stats(records, site_total)
        last_manual = self.get_data("last_manual") or {}

        blocks: List[Dict[str, Any]] = [self.__build_console_card(info, today_stats, last_manual)]
        running_card = self.__build_running_card(task_state)
        if running_card:
            blocks.append(running_card)
        blocks.append(self.__build_stats_row(today_stats, total_stats))
        prize_card = self.__build_prize_pool(info.get("prizes") or [])
        if prize_card:
            blocks.append(prize_card)
        blocks.append(self.__build_recent_row(site_records, today_stats))
        blocks.append(self.__build_records_table(records))
        return [
            {
                "component": "div",
                "props": {"style": "display:flex;flex-direction:column;gap:12px"},
                "content": blocks
            }
        ]

    # ---- 详情页：卡片构建 ----

    def __build_console_card(self, info: Dict[str, Any], today_stats: Dict[str, Any],
                             last_manual: Dict[str, Any]) -> Dict[str, Any]:
        cookie_ok = info.get("cookie_ok")
        dot_color = "rgb(var(--v-theme-success))" if cookie_ok else "rgb(var(--v-theme-error))"
        status_text = "Cookie 正常" if cookie_ok else "Cookie 异常"
        magic = info.get("current_magic")
        magic_text = self.__format_number(magic) if magic not in (None, "-") else "-"

        net = today_stats.get("net_bonus") or 0
        net_color = "rgb(var(--v-theme-success))" if net >= 0 else "rgb(var(--v-theme-error))"
        net_prefix = "+" if net > 0 else ""

        summary_items = [
            self.__inline_metric("今日已抽", f"{self.__format_thousands(today_stats.get('spins') or 0)} 次"),
            self.__inline_metric("今日魔力", f"{self.__format_number(today_stats.get('bonus') or 0)}"),
            self.__inline_metric("今日流量", f"{self.__format_number(today_stats.get('traffic') or 0)} GB"),
            self.__inline_metric("今日 VIP", f"{today_stats.get('vip') or 0} 次"),
            self.__inline_metric("净魔力", f"{net_prefix}{self.__format_number(net)}", color=net_color),
        ]

        action_buttons: List[Dict[str, Any]] = []
        for count in (100, 500, 1000):
            action_buttons.append(self.__action_btn(f"立即抽 {count} 次", f"run/{count}"))
        action_buttons.append({
            "component": "div",
            "props": {"style": "display:flex;gap:8px;align-items:center"},
            "content": [
                {
                    "component": "input",
                    "props": {
                        "id": "baozi-custom-count",
                        "type": "number",
                        "min": "10",
                        "step": "10",
                        "placeholder": "自定义次数",
                        "style": ("width:112px;padding:6px 8px;border-radius:6px;font-size:13px;"
                                  "border:1px solid rgba(var(--v-theme-on-surface),0.24);"
                                  "background:transparent;color:rgb(var(--v-theme-on-surface))")
                    }
                },
                {
                    "component": "VBtn",
                    "props": {
                        "variant": "tonal",
                        "size": "small",
                        "color": "primary",
                        "onclick": ("(function(){var el=document.getElementById('baozi-custom-count');"
                                    "var v=parseInt(el&&el.value,10);"
                                    "if(!v||v<10){alert('请输入至少 10 次');return;}"
                                    "v=Math.floor(v/10)*10;"
                                    "if(v>10000){alert('单次最多 10000 次（约 3 小时）。要抽更多请分多次执行，或改配置里的每日目标。');return;}"
                                    "window.MoviePilotAPI.post('plugin/BaoziLottery/run/'+v,{}).then(function(r){"
                                    "if(r&&r.success===false){alert('启动失败：'+(r.message||'未知原因'));return;}"
                                    "setTimeout(function(){window.location.reload();},800);"
                                    "}).catch(function(err){alert('请求失败：'+err);});})()")
                    },
                    "text": "抽"
                }
            ]
        })

        last_line = self.__last_manual_line(last_manual)

        magic_value = self.__safe_float(info.get("current_magic"), 0) if info.get("current_magic") not in (None, "-") else 0
        action_notes: List[Dict[str, Any]] = []
        if magic_value > 0:
            approx_spins = int(magic_value // self.COST_PER_SPIN)
            action_notes.append({
                "component": "div",
                "props": {"style": "margin-top:8px;font-size:12px;color:rgba(var(--v-theme-on-surface),0.42)"},
                "text": (f"按当前魔力约可抽 {self.__format_thousands(approx_spins)} 次"
                         f"（每次 {self.__format_thousands(self.COST_PER_SPIN)} 魔力，未计中奖返还）")
            })

        return {
            "component": "VCard",
            "props": {
                "variant": "flat",
                "style": ("border:1px solid rgba(var(--v-theme-on-surface),0.08);"
                          "display:flex;flex-direction:column")
            },
            "content": [
                {
                    "component": "VCardText",
                    "props": {"style": "padding:18px 20px"},
                    "content": [
                        {
                            "component": "div",
                            "props": {"style": "display:flex;justify-content:space-between;align-items:flex-start;gap:16px;flex-wrap:wrap"},
                            "content": [
                                {
                                    "component": "div",
                                    "content": [
                                        {
                                            "component": "div",
                                            "props": {"style": "font-size:12px;color:rgba(var(--v-theme-on-surface),0.62)"},
                                            "text": "当前魔力"
                                        },
                                        {
                                            "component": "div",
                                            "props": {"style": ("font-size:46px;line-height:1.08;font-weight:600;"
                                                                "font-variant-numeric:tabular-nums;margin-top:2px")},
                                            "text": magic_text
                                        },
                                        {
                                            "component": "div",
                                            "props": {"style": "display:flex;flex-wrap:wrap;gap:6px 22px;margin-top:10px"},
                                            "content": summary_items
                                        }
                                    ]
                                },
                                {
                                    "component": "div",
                                    "props": {"style": "text-align:right;display:flex;flex-direction:column;align-items:flex-end;gap:6px"},
                                    "content": [
                                        {
                                            "component": "div",
                                            "props": {"style": "display:flex;align-items:center;gap:6px;font-size:13px"},
                                            "content": [
                                                {
                                                    "component": "span",
                                                    "props": {"style": f"width:8px;height:8px;border-radius:50%;background:{dot_color};display:inline-block"},
                                                    "text": ""
                                                },
                                                {
                                                    "component": "span",
                                                    "props": {"style": "color:rgba(var(--v-theme-on-surface),0.72)"},
                                                    "text": status_text
                                                }
                                            ]
                                        },
                                        {
                                            "component": "div",
                                            "props": {"style": "font-size:12px;color:rgba(var(--v-theme-on-surface),0.42)"},
                                            "text": f"更新于 {info.get('updated_at') or '-'}"
                                        },
                                        self.__action_btn("刷新", "refresh", variant="text", size="x-small")
                                    ]
                                }
                            ]
                        },
                        {
                            "component": "div",
                            "props": {"style": "height:1px;background:rgba(var(--v-theme-on-surface),0.09);margin:14px 0 12px"}
                        },
                        {
                            "component": "div",
                            "props": {"style": "display:flex;flex-wrap:wrap;gap:8px;align-items:center"},
                            "content": action_buttons
                        },
                        *action_notes,
                        {
                            "component": "div",
                            "props": {"style": "margin-top:10px"},
                            "content": [last_line] if last_line else []
                        }
                    ]
                }
            ]
        }

    def __build_running_card(self, state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not state or not state.get("running"):
            return None
        updated = self.__safe_float(state.get("updated_at"), 0)
        age = time.time() - updated if updated else 99999
        stale = age > self.TASK_STALE_SECONDS
        target = self.__safe_int(state.get("target"), 0)
        ten_done = self.__safe_int(state.get("ten_done"), 0)
        ten_plan = self.__safe_int(state.get("ten_plan"), 0)
        started = self.__safe_float(state.get("started_at"), 0)
        elapsed = max(0, int(updated - started)) if started else 0

        remain_text = "-"
        if ten_done and elapsed and ten_plan > ten_done:
            rate = ten_done / max(elapsed, 1)
            if rate > 0:
                remain = int((ten_plan - ten_done) / rate)
                remain_text = self.__format_duration(remain)

        color = "warning" if stale else "primary"
        title = "任务已中断（超过 5 分钟无进度）" if stale else "抽奖任务运行中"
        hint = ("后台线程已停止更新，可能被重启打断；可再次点「立即抽」重新开始。"
                if stale else "每 10 次抽奖约 10–15 秒，页面点「刷新」看最新进度。")
        done_spins = ten_done * 10
        progress_pct = round(ten_done * 100 / ten_plan, 1) if ten_plan else 0
        progress_pct = min(progress_pct, 100.0)

        header_right: Dict[str, Any] = {
            "component": "div",
            "props": {"style": "font-size:13px;font-variant-numeric:tabular-nums;color:rgba(var(--v-theme-on-surface),0.72)"},
            "text": f"已抽 {self.__format_thousands(done_spins)} / {self.__format_thousands(target)} 次 · 预计还需 {remain_text}"
        }

        return {
            "component": "VCard",
            "props": {
                "variant": "flat",
                "style": (f"border:1px solid rgba(var(--v-theme-{color}),0.35);"
                          "display:flex;flex-direction:column")
            },
            "content": [
                {
                    "component": "VCardText",
                    "props": {"style": "padding:14px 20px"},
                    "content": [
                        {
                            "component": "div",
                            "props": {"style": "display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap"},
                            "content": [
                                {
                                    "component": "div",
                                    "props": {"style": "display:flex;align-items:center;gap:8px"},
                                    "content": [
                                        {
                                            "component": "span",
                                            "props": {"style": (f"width:8px;height:8px;border-radius:50%;"
                                                              f"background:rgb(var(--v-theme-{color}));display:inline-block")},
                                            "text": ""
                                        },
                                        {
                                            "component": "span",
                                            "props": {"style": "font-size:14px;font-weight:600"},
                                            "text": title
                                        },
                                        {
                                            "component": "span",
                                            "props": {"style": "font-size:12px;color:rgba(var(--v-theme-on-surface),0.62)"},
                                            "text": f"{'手动' if state.get('source') == 'manual' else '定时'}任务 · 已用 {self.__format_duration(elapsed)}"
                                        }
                                    ]
                                },
                                header_right
                            ]
                        },
                        {
                            "component": "div",
                            "props": {"style": "display:flex;align-items:center;gap:12px;margin-top:10px"},
                            "content": [
                                {
                                    "component": "div",
                                    "props": {"style": "flex:1;min-width:0"},
                                    "content": [{
                                        "component": "VProgressLinear",
                                        "props": {
                                            "model-value": progress_pct,
                                            "height": 8,
                                            "rounded": True,
                                            "color": color,
                                            "style": "width:100%"
                                        }
                                    }]
                                },
                                {
                                    "component": "span",
                                    "props": {"style": "font-size:13px;font-variant-numeric:tabular-nums;min-width:48px;text-align:right"},
                                    "text": f"{progress_pct}%"
                                }
                            ]
                        },
                        {
                            "component": "div",
                            "props": {"style": "display:flex;justify-content:space-between;align-items:center;gap:12px;margin-top:10px;flex-wrap:wrap"},
                            "content": [
                                {
                                    "component": "div",
                                    "props": {"style": "font-size:12px;color:rgba(var(--v-theme-on-surface),0.42)"},
                                    "text": hint
                                },
                                self.__action_btn("停止任务", "stop", color="error", variant="tonal")
                            ]
                        }
                    ]
                }
            ]
        }

    def __build_stats_row(self, today_stats: Dict[str, Any], total_stats: Dict[str, Any]) -> Dict[str, Any]:
        today_cells = [
            self.__stat_cell("抽奖次数", f"{self.__format_thousands(today_stats.get('spins') or 0)} 次"),
            self.__stat_cell("魔力收益", self.__format_number(today_stats.get("bonus") or 0)),
            self.__stat_cell("流量收益", f"{self.__format_number(today_stats.get('traffic') or 0)} GB"),
            self.__stat_cell("VIP", f"{today_stats.get('vip') or 0} 次"),
            self.__stat_cell("补签卡", f"{today_stats.get('signcard') or 0} 张"),
        ]
        total_cells = [
            self.__stat_cell("站点累计抽奖", f"{self.__format_thousands(total_stats.get('site_total') or 0)} 次"),
            self.__stat_cell("近 30 轮抽奖", f"{self.__format_thousands(total_stats.get('spins') or 0)} 次"),
            self.__stat_cell("近 30 轮魔力", self.__format_number(total_stats.get("bonus") or 0)),
            self.__stat_cell("近 30 轮流量", f"{self.__format_number(total_stats.get('traffic') or 0)} GB"),
            self.__stat_cell("近 30 轮 VIP", f"{total_stats.get('vip') or 0} 次"),
        ]
        return {
            "component": "div",
            "props": {"style": "display:flex;gap:12px;align-items:stretch;flex-wrap:wrap"},
            "content": [
                self.__panel("今日战报", "插件口径，按已完成任务统计", today_cells, "flex:1 1 380px"),
                self.__panel("累计统计", "站点口径含手动抽奖；近 30 轮为本插件记录", total_cells, "flex:1 1 380px"),
            ]
        }

    def __build_prize_pool(self, prizes: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        items = [p for p in prizes if p.get("label") and p.get("label") != "谢谢参与"]
        if not items:
            return None
        items = sorted(items, key=lambda p: self.__safe_float(p.get("probability"), 0), reverse=True)
        cells: List[Dict[str, Any]] = []
        for item in items:
            prob = self.__safe_float(item.get("probability"), 0)
            cells.append({
                "component": "div",
                "props": {"style": ("flex:1 1 132px;min-width:120px;padding:8px 10px;border-radius:8px;"
                                    "background:rgba(var(--v-theme-on-surface),0.04);"
                                    "border:1px solid rgba(var(--v-theme-on-surface),0.06)")},
                "content": [
                    {
                        "component": "div",
                        "props": {"style": "font-size:12px;color:rgba(var(--v-theme-on-surface),0.72);white-space:nowrap;overflow:hidden;text-overflow:ellipsis"},
                        "text": item.get("label")
                    },
                    {
                        "component": "div",
                        "props": {"style": "font-size:17px;font-weight:600;font-variant-numeric:tabular-nums;margin-top:2px"},
                        "text": f"{self.__format_number(prob)}%"
                    }
                ]
            })
        return self.__panel("奖品池与概率", "站点公布的真实概率，抽奖时按此权重产出", cells, "")

    def __build_recent_row(self, site_records: List[Dict[str, Any]],
                           today_stats: Dict[str, Any]) -> Dict[str, Any]:
        rows: List[Dict[str, Any]] = []
        for item in site_records[:10]:
            created = str(item.get("created_at") or "")
            result = str(item.get("result") or "-")
            cost = self.__safe_int(item.get("cost_bonus"), 0)
            is_big = any(word in result for word in ("VIP", "邀请", "勋章", "改名卡", "彩虹"))
            rows.append({
                "component": "tr",
                "content": [
                    {
                        "component": "td",
                        "props": {"style": "padding:6px 8px;font-size:12.5px;color:rgba(var(--v-theme-on-surface),0.62);white-space:nowrap;width:96px"},
                        "text": created[5:] if len(created) > 10 else created
                    },
                    {
                        "component": "td",
                        "props": {"style": ("padding:6px 8px;font-size:12.5px;"
                                            + ("color:rgb(var(--v-theme-success));font-weight:600" if is_big else ""))},
                        "text": result
                    },
                    {
                        "component": "td",
                        "props": {"style": "padding:6px 8px;font-size:12.5px;text-align:right;color:rgba(var(--v-theme-on-surface),0.42);white-space:nowrap;width:76px;font-variant-numeric:tabular-nums"},
                        "text": f"-{self.__format_thousands(cost)}"
                    }
                ]
            })
        if not rows:
            rows.append({
                "component": "tr",
                "content": [{
                    "component": "td",
                    "props": {"colspan": 3, "style": "padding:12px 8px;font-size:13px;color:rgba(var(--v-theme-on-surface),0.42)"},
                    "text": "暂无抽奖记录（Cookie 失效或尚未抽奖）"
                }]
            })

        recent_card = {
            "component": "VCard",
            "props": {"variant": "flat", "style": ("border:1px solid rgba(var(--v-theme-on-surface),0.08);"
                                                   "display:flex;flex-direction:column;flex:1 1 460px;min-width:0")},
            "content": [
                {
                    "component": "VCardText",
                    "props": {"style": "padding:14px 18px"},
                    "content": [
                        {
                            "component": "div",
                            "props": {"style": "display:flex;justify-content:space-between;align-items:baseline;margin-bottom:6px"},
                            "content": [
                                {"component": "span", "props": {"style": "font-size:14px;font-weight:600"}, "text": "最近中奖"},
                                {"component": "span", "props": {"style": "font-size:12px;color:rgba(var(--v-theme-on-surface),0.42)"}, "text": "站点实时记录"}
                            ]
                        },
                        {
                            "component": "VTable",
                            "props": {"class": "text-body-2"},
                            "content": [
                                {"component": "thead", "content": [{
                                    "component": "tr",
                                    "content": [
                                        {"component": "th", "props": {"style": "padding:4px 8px;font-size:12px;text-align:left;width:96px"}, "text": "时间"},
                                        {"component": "th", "props": {"style": "padding:4px 8px;font-size:12px;text-align:left"}, "text": "中奖结果"},
                                        {"component": "th", "props": {"style": "padding:4px 8px;font-size:12px;text-align:right;width:76px"}, "text": "花费"},
                                    ]
                                }]},
                                {"component": "tbody", "content": rows}
                            ]
                        }
                    ]
                }
            ]
        }

        today_items = today_stats.get("prize_items") or []
        chart_card = self.__chart_card("今日奖品分布", "按今日已完成任务的中奖明细统计", today_items)
        return {
            "component": "div",
            "props": {"style": "display:flex;gap:12px;align-items:stretch;flex-wrap:wrap"},
            "content": [recent_card, chart_card]
        }

    def __build_records_table(self, records: List[Dict[str, Any]]) -> Dict[str, Any]:
        rows: List[Dict[str, Any]] = []
        for record in records[:12]:
            status = str(record.get("status") or "")
            status_color = {
                "completed": "success",
                "stopped": "warning",
                "quota_exhausted": "warning",
                "auth_failed": "error",
                "failed": "error",
            }.get(status, "primary")
            spins = self.__safe_int(record.get("ten_requests"), 0) * 10
            message = str(record.get("message") or "")
            rows.append({
                "component": "tr",
                "content": [
                    {
                        "component": "td",
                        "props": {"style": "padding:6px 8px;font-size:12.5px;color:rgba(var(--v-theme-on-surface),0.62);white-space:nowrap;width:128px"},
                        "text": str(record.get("date") or "-")
                    },
                    {
                        "component": "td",
                        "props": {"style": "padding:6px 8px;font-size:12.5px;text-align:right;width:72px;font-variant-numeric:tabular-nums"},
                        "text": f"{self.__format_thousands(spins)}"
                    },
                    {
                        "component": "td",
                        "props": {"style": "padding:6px 8px;font-size:12.5px;text-align:right;width:92px;font-variant-numeric:tabular-nums;color:rgb(var(--v-theme-success))"},
                        "text": self.__format_number(record.get("bonus") or 0)
                    },
                    {
                        "component": "td",
                        "props": {"style": "padding:6px 8px;font-size:12.5px;text-align:right;width:80px;font-variant-numeric:tabular-nums"},
                        "text": str(record.get("traffic_text") or "-")
                    },
                    {
                        "component": "td",
                        "props": {"style": f"padding:6px 8px;font-size:12.5px;white-space:nowrap;width:76px;color:rgb(var(--v-theme-{status_color}))"},
                        "text": str(record.get("status_text") or status)
                    },
                    {
                        "component": "td",
                        "props": {"style": "padding:6px 8px;font-size:12px;color:rgba(var(--v-theme-on-surface),0.42)"},
                        "text": message
                    }
                ]
            })
        if not rows:
            rows.append({
                "component": "tr",
                "content": [{
                    "component": "td",
                    "props": {"colspan": 6, "style": "padding:12px 8px;font-size:13px;color:rgba(var(--v-theme-on-surface),0.42)"},
                    "text": "还没有任务记录"
                }]
            })

        return {
            "component": "VCard",
            "props": {"variant": "flat", "style": "border:1px solid rgba(var(--v-theme-on-surface),0.08);display:flex;flex-direction:column"},
            "content": [
                {
                    "component": "VCardText",
                    "props": {"style": "padding:14px 18px"},
                    "content": [
                        {
                            "component": "div",
                            "props": {"style": "display:flex;justify-content:space-between;align-items:baseline;margin-bottom:6px"},
                            "content": [
                                {"component": "span", "props": {"style": "font-size:14px;font-weight:600"}, "text": "任务记录"},
                                {"component": "span", "props": {"style": "font-size:12px;color:rgba(var(--v-theme-on-surface),0.42)"}, "text": f"最近 {min(len(records), 12)} 轮"},
                            ]
                        },
                        {
                            "component": "div",
                            "props": {"style": "overflow-x:auto"},
                            "content": [{
                                "component": "VTable",
                                "props": {"class": "text-body-2"},
                                "content": [
                                    {"component": "thead", "content": [{
                                        "component": "tr",
                                        "content": [
                                            {"component": "th", "props": {"style": "padding:4px 8px;font-size:12px;text-align:left;width:128px"}, "text": "完成时间"},
                                            {"component": "th", "props": {"style": "padding:4px 8px;font-size:12px;text-align:right;width:72px"}, "text": "抽奖"},
                                            {"component": "th", "props": {"style": "padding:4px 8px;font-size:12px;text-align:right;width:92px"}, "text": "魔力"},
                                            {"component": "th", "props": {"style": "padding:4px 8px;font-size:12px;text-align:right;width:80px"}, "text": "流量"},
                                            {"component": "th", "props": {"style": "padding:4px 8px;font-size:12px;text-align:left;width:76px"}, "text": "状态"},
                                            {"component": "th", "props": {"style": "padding:4px 8px;font-size:12px;text-align:left"}, "text": "说明"},
                                        ]
                                    }]},
                                    {"component": "tbody", "content": rows}
                                ]
                            }]
                        }
                    ]
                }
            ]
        }

    # ---- 详情页：小组件 ----

    @staticmethod
    def __inline_metric(label: str, value: str, color: str = "") -> Dict[str, Any]:
        value_style = "font-size:14px;font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap"
        if color:
            value_style += f";color:{color}"
        return {
            "component": "div",
            "props": {"style": "display:flex;align-items:baseline;gap:6px"},
            "content": [
                {"component": "span", "props": {"style": "font-size:12px;color:rgba(var(--v-theme-on-surface),0.62);white-space:nowrap"}, "text": label},
                {"component": "span", "props": {"style": value_style}, "text": value},
            ]
        }

    @staticmethod
    def __stat_cell(label: str, value: str) -> Dict[str, Any]:
        return {
            "component": "div",
            "props": {"style": ("flex:1 1 0;min-width:88px;padding:8px 10px;border-radius:8px;"
                                "background:rgba(var(--v-theme-on-surface),0.03)")},
            "content": [
                {"component": "div", "props": {"style": "font-size:11px;color:rgba(var(--v-theme-on-surface),0.62);white-space:nowrap"}, "text": label},
                {"component": "div", "props": {"style": "font-size:16px;font-weight:600;font-variant-numeric:tabular-nums;margin-top:2px;white-space:nowrap"}, "text": value},
            ]
        }

    @staticmethod
    def __panel(title: str, subtitle: str, cells: List[Dict[str, Any]], flex: str) -> Dict[str, Any]:
        style = "border:1px solid rgba(var(--v-theme-on-surface),0.08);display:flex;flex-direction:column"
        if flex:
            style += f";{flex}"
        return {
            "component": "VCard",
            "props": {"variant": "flat", "style": style},
            "content": [
                {
                    "component": "VCardText",
                    "props": {"style": "padding:14px 18px"},
                    "content": [
                        {
                            "component": "div",
                            "props": {"style": "display:flex;justify-content:space-between;align-items:baseline;margin-bottom:10px;flex-wrap:wrap;gap:4px"},
                            "content": [
                                {"component": "span", "props": {"style": "font-size:14px;font-weight:600"}, "text": title},
                                {"component": "span", "props": {"style": "font-size:11.5px;color:rgba(var(--v-theme-on-surface),0.42)"}, "text": subtitle},
                            ]
                        },
                        {
                            "component": "div",
                            "props": {"style": "display:flex;flex-wrap:wrap;gap:8px"},
                            "content": cells
                        }
                    ]
                }
            ]
        }

    CHART_PALETTE = ["#5b8def", "#2e9e5b", "#c98a1a", "#d9534f",
                     "#8d51f9", "#2f87c9", "#e07a5f", "#7a8b99"]

    def __chart_card(self, title: str, subtitle: str, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        chart_items = [i for i in items if self.__safe_int(i.get("count"), 0) > 0][:8]
        body: List[Dict[str, Any]]
        if chart_items:
            body = [{
                "component": "VApexChart",
                "props": {
                    "height": 236,
                    "options": {
                        "chart": {"type": "donut", "toolbar": {"show": False}},
                        "labels": [i.get("name") for i in chart_items],
                        "colors": self.CHART_PALETTE[:len(chart_items)],
                        "legend": {"show": False},
                        "dataLabels": {"enabled": False},
                        "stroke": {"width": 0},
                        "plotOptions": {"pie": {"expandOnClick": False, "donut": {"size": "62%"}}},
                        "noData": {"text": "暂无数据"}
                    },
                    "series": [self.__safe_int(i.get("count"), 0) for i in chart_items]
                }
            }]
            legend_items = []
            for idx, item in enumerate(chart_items):
                legend_items.append({
                    "component": "div",
                    "props": {"style": "display:flex;align-items:center;gap:6px;font-size:12px;min-width:0"},
                    "content": [
                        {
                            "component": "span",
                            "props": {"style": (f"width:8px;height:8px;border-radius:2px;flex:none;"
                                              f"background:{self.CHART_PALETTE[idx % len(self.CHART_PALETTE)]};"
                                              "display:inline-block")},
                            "text": ""
                        },
                        {
                            "component": "span",
                            "props": {"style": "color:rgba(var(--v-theme-on-surface),0.72);white-space:nowrap;overflow:hidden;text-overflow:ellipsis"},
                            "text": str(item.get("name") or "")
                        },
                        {
                            "component": "span",
                            "props": {"style": "color:rgba(var(--v-theme-on-surface),0.42);font-variant-numeric:tabular-nums;flex:none"},
                            "text": f"×{item.get('count')}"
                        }
                    ]
                })
            body.append({
                "component": "div",
                "props": {"style": "display:flex;flex-wrap:wrap;gap:6px 14px;margin-top:10px;justify-content:center"},
                "content": legend_items
            })
        else:
            body = [{
                "component": "div",
                "props": {"style": "height:236px;display:flex;align-items:center;justify-content:center;font-size:13px;color:rgba(var(--v-theme-on-surface),0.42)"},
                "text": "今日暂无中奖记录"
            }]
        return {
            "component": "VCard",
            "props": {"variant": "flat", "style": ("border:1px solid rgba(var(--v-theme-on-surface),0.08);"
                                                   "display:flex;flex-direction:column;flex:1 1 380px;min-width:0")},
            "content": [
                {
                    "component": "VCardText",
                    "props": {"style": "padding:14px 18px"},
                    "content": [
                        {
                            "component": "div",
                            "props": {"style": "display:flex;justify-content:space-between;align-items:baseline;margin-bottom:8px;flex-wrap:wrap;gap:4px"},
                            "content": [
                                {"component": "span", "props": {"style": "font-size:14px;font-weight:600"}, "text": title},
                                {"component": "span", "props": {"style": "font-size:11.5px;color:rgba(var(--v-theme-on-surface),0.42)"}, "text": subtitle},
                            ]
                        },
                    ] + body
                }
            ]
        }

    def __last_manual_line(self, last_manual: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not last_manual or not last_manual.get("at"):
            return None
        ok = bool(last_manual.get("ok"))
        color = "success" if ok else "error"
        at = str(last_manual.get("at") or "")
        at_short = at[11:16] if len(at) >= 16 else at
        text = f"最近操作：{at_short} {last_manual.get('action') or ''} · {last_manual.get('message') or ''}"
        return {
            "component": "div",
            "props": {"style": "display:flex;align-items:center;gap:6px;font-size:12.5px"},
            "content": [
                {
                    "component": "span",
                    "props": {"style": (f"width:7px;height:7px;border-radius:50%;"
                                      f"background:rgb(var(--v-theme-{color}));display:inline-block;flex:none")},
                    "text": ""
                },
                {
                    "component": "span",
                    "props": {"style": f"color:rgb(var(--v-theme-{color}))"},
                    "text": text
                }
            ]
        }

    @staticmethod
    def __action_btn(label: str, path: str, color: str = "primary",
                     variant: str = "tonal", icon: str = "", size: str = "small") -> Dict[str, Any]:
        props: Dict[str, Any] = {"variant": variant, "size": size, "color": color}
        if icon:
            props["prepend-icon"] = icon
        return {
            "component": "VBtn",
            "props": props,
            "text": label,
            "events": {"click": {"api": f"plugin/BaoziLottery/{path}", "method": "post"}}
        }

    # ------------------------------------------------------------------ API

    def run_api(self) -> Dict[str, Any]:
        return self.__start_task(None, "立即抽奖")

    def run_count_api(self, count: int) -> Dict[str, Any]:
        count = self.__safe_int(count, 0, min_value=0)
        if count <= 0:
            return {"success": False, "message": "抽奖次数必须大于 0"}
        if count % 10 != 0:
            return {"success": False, "message": "抽奖次数必须是 10 的整数倍"}
        if count > 10000:
            return {"success": False, "message": "单次最多 10000 次（约 3 小时）；要抽更多请分多次执行"}
        return self.__start_task(count, f"立即抽 {count} 次")

    def stop_api(self) -> Dict[str, Any]:
        self.save_data("stop_requested", True)
        self.__set_last_manual("停止任务", True, "已发送停止请求，当前批次结束后停止")
        logger.info("收到手动停止请求，任务将在当前批次结束后停止")
        return {"success": True, "message": "已发送停止请求，当前批次结束后停止"}

    def refresh_api(self) -> Dict[str, Any]:
        self.save_data("lottery_info_cache", {})
        self.__set_last_manual("刷新信息", True, "已清除缓存，页面将重新拉取站点数据")
        return {"success": True, "message": "已刷新"}

    def __start_task(self, count: Optional[int], action: str) -> Dict[str, Any]:
        state = self.__get_task_state()
        if state.get("running") and time.time() - self.__safe_float(state.get("updated_at"), 0) < self.TASK_STALE_SECONDS:
            message = "已有抽奖任务正在执行，请等待结束或先点「停止」"
            self.__set_last_manual(action, False, message)
            return {"success": False, "message": message}
        if not self._enabled:
            message = "插件未启用，先在配置页打开「启用插件」"
            self.__set_last_manual(action, False, message)
            return {"success": False, "message": message}
        target = self.__safe_int(count if count else self._target_count, 2000, min_value=10)
        if target % 10 != 0:
            message = "抽奖次数必须是 10 的整数倍"
            self.__set_last_manual(action, False, message)
            return {"success": False, "message": message}
        logger.info(f"收到手动抽奖请求：{action}，目标 {target} 次")
        self.__set_last_manual(action, True, f"已启动，目标 {target} 次，进度见上方运行状态")
        threading.Thread(target=self.run_lottery_task, args=(target,), daemon=True).start()
        return {"success": True, "message": f"已在后台启动，目标 {target} 次"}

    # ------------------------------------------------------------------ 任务

    def run_lottery_task(self, count: Optional[int] = None) -> Dict[str, Any]:
        if not self._lock.acquire(blocking=False):
            logger.warn("抽奖任务启动失败：已有任务正在执行")
            return {"status": "running", "message": "已有抽奖任务正在执行"}
        started = time.time()
        state = {
            "running": True,
            "target": 0,
            "completed": 0,
            "ten_done": 0,
            "ten_plan": 0,
            "started_at": started,
            "updated_at": started,
            "source": "manual" if count else "auto",
        }
        task_started = False
        try:
            prev = self.__get_task_state()
            if prev.get("running") and time.time() - self.__safe_float(prev.get("updated_at"), 0) < self.TASK_STALE_SECONDS:
                logger.warn("抽奖任务启动失败：另一个实例的任务仍在运行")
                return {"status": "running", "message": "已有抽奖任务正在执行"}

            cookie = (self._cookie or self.__get_site_cookie() or "").strip()
            if not cookie or "c_secure_pass=" not in cookie:
                logger.warn("抽奖任务终止：缺少包含 c_secure_pass 的 Baozi Cookie")
                result = self.__new_result(status="auth_failed", message="缺少包含 c_secure_pass 的 Baozi Cookie")
                self.__finish_task(result)
                return result

            target_count = self.__safe_int(count if count else self._target_count, 2000, min_value=1)
            if target_count % 10 != 0:
                result = self.__new_result(target_count=target_count, planned_ten=target_count // 10, planned_one=0)
                result["status"] = "failed"
                result["message"] = "抽奖次数必须是 10 的整数倍"
                self.__finish_task(result)
                logger.warn(f"抽奖任务终止：目标抽奖次数 {target_count} 不是 10 的整数倍")
                return result

            ten_plan = target_count // 10
            self.save_data("stop_requested", False)
            state.update(target=target_count, ten_plan=ten_plan)
            self.__save_task_state(state)
            task_started = True
            logger.info(f"抽奖任务开始：目标={target_count}，10连抽计划={ten_plan}")
            result = self.__new_result(target_count=target_count, planned_ten=ten_plan, planned_one=0)
            consecutive_auth_errors = 0
            consecutive_request_errors = 0

            request_sequence = [10] * ten_plan
            for index, request_count in enumerate(request_sequence, start=1):
                if self.get_data("stop_requested"):
                    result["status"] = "stopped"
                    result["message"] = "已手动停止"
                    logger.info(f"抽奖任务收到停止请求，在第 {index} 批前停止")
                    break
                logger.info(f"开始第{index}次抽奖请求：count={request_count}")
                response_data, error_kind, message = self.__post_spin_with_retry(count=request_count, cookie=cookie)
                if error_kind == "quota_exhausted":
                    logger.warn(f"抽奖额度不足，任务停止：{message}")
                    result["status"] = "quota_exhausted"
                    result["message"] = message
                    break
                if error_kind == "auth_failed":
                    consecutive_auth_errors += 1
                    consecutive_request_errors = 0
                    result["message"] = message
                    logger.warn(f"抽奖请求出现 Cookie/权限类错误：{message}")
                    if consecutive_auth_errors >= 3:
                        result["status"] = "auth_failed"
                        result["message"] = "连续 3 次 Cookie/权限类失败，任务已熔断"
                        break
                    self.__sleep_between_requests()
                    continue
                if error_kind == "rate_limit":
                    result["message"] = message
                    logger.warn(f"抽奖请求触发频率限制：{message}，等待后重试")
                    self.__sleep_for_rate_limit()
                    continue
                if error_kind == "no_prize":
                    consecutive_request_errors += 1
                    consecutive_auth_errors = 0
                    result["message"] = message
                    logger.warn(f"抽奖请求成功但无奖品信息：{message}，当前连续失败次数={consecutive_request_errors}")
                    if consecutive_request_errors >= 3:
                        result["status"] = "failed"
                        result["message"] = "连续 3 次无奖品信息，任务已熔断"
                        break
                    self.__sleep_between_requests()
                    continue
                if error_kind:
                    consecutive_request_errors += 1
                    consecutive_auth_errors = 0
                    result["message"] = message
                    logger.warn(f"抽奖请求失败：{message}，当前连续失败次数={consecutive_request_errors}")
                    if consecutive_request_errors >= 3:
                        result["status"] = "failed"
                        result["message"] = "连续 3 次请求失败，任务已熔断"
                        break
                    self.__sleep_between_requests()
                    continue

                consecutive_auth_errors = 0
                consecutive_request_errors = 0
                self.__merge_response(result, response_data, request_count)
                if self.__contains_vip_prize(response_data):
                    vip_hits = int(result.get("vip_hit_count") or 0) + 1
                    result["vip_hit_count"] = vip_hits
                    logger.info(f"本次抽中 VIP（累计第 {vip_hits} 次），继续抽奖不停止")
                state.update(completed=result.get("completed_count") or 0,
                             ten_done=index,
                             updated_at=time.time())
                self.__save_task_state(state)
                self.__sleep_between_requests()
                if index % 20 == 0 and index < ten_plan:
                    rest = random.randint(30, 60)
                    logger.info(f"已完成 {index}/{ten_plan} 批，休息 {rest} 秒降低站点风控风险")
                    time.sleep(rest)

            if result["status"] == "running":
                result["status"] = "completed"
                result["message"] = "抽奖任务完成"
            self.__finish_task(result)
            logger.info(
                f"抽奖任务结束：状态={result.get('status_text')}，目标={result.get('target_count')}，"
                f"完成={result.get('completed_count')}，10连抽={result.get('ten_requests')}"
            )
            return result
        finally:
            if task_started:
                state["running"] = False
                state["updated_at"] = time.time()
                self.__save_task_state(state)
            self._lock.release()

    # ------------------------------------------------------------------ 任务状态

    def __save_task_state(self, state: Dict[str, Any]):
        try:
            self.save_data("task_state", state)
        except Exception as err:
            logger.debug(f"保存任务状态失败：{err}")

    def __get_task_state(self) -> Dict[str, Any]:
        state = self.get_data("task_state") or {}
        return state if isinstance(state, dict) else {}

    def __set_last_manual(self, action: str, ok: bool, message: str):
        try:
            self.save_data("last_manual", {
                "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "action": action,
                "ok": bool(ok),
                "message": message,
            })
        except Exception as err:
            logger.debug(f"保存最近操作失败：{err}")

    # ------------------------------------------------------------------ 命令

    @eventmanager.register(EventType.PluginAction)
    def handle_command(self, event: Event):
        """
        处理用户命令
        :param event: 事件数据
        """
        if not self._enabled:
            return

        if not event or not event.event_data:
            return

        # 检查是否是本插件的命令
        if event.event_data.get("action") != "baozi_lottery":
            return

        # 获取命令文本和参数
        event_data = event.event_data or {}

        def collect_strings(data):
            strings = []
            if isinstance(data, str):
                return [data]
            if isinstance(data, dict):
                for value in data.values():
                    strings.extend(collect_strings(value))
            elif isinstance(data, list):
                for item in data:
                    strings.extend(collect_strings(item))
            return strings

        all_text = " ".join(s for s in collect_strings(event_data) if s and isinstance(s, str)).strip()
        cmd_text = all_text

        def extract_count_from_suffix(suffix: str) -> Optional[int]:
            if not suffix:
                return None
            for token in suffix.split():
                if re.fullmatch(r"\d+", token):
                    return self.__safe_int(token, None, min_value=1)
            # 兼容包含纯数字的其它分隔形式
            match = re.search(r"(?<!\d)(\d+)(?!\d)", suffix)
            if match:
                return self.__safe_int(match.group(1), None, min_value=1)
            return None

        # 优先从 /bzcj 命令后直接提取数字参数，避免捕获后面其它字段中的无关数字
        count = None
        cmd_match = re.search(r"/bzcj\b(?:\s*[:=]?\s*)(.*)$", all_text, flags=re.IGNORECASE)
        if cmd_match:
            suffix = cmd_match.group(1)
            count = extract_count_from_suffix(suffix)
            cmd_text = f"/bzcj {count}" if count is not None else cmd_text

        if count is None:
            action_match = re.search(r"(?:/bzcj\b|baozi_lottery\b)(.*)$", all_text, flags=re.IGNORECASE)
            if action_match:
                suffix = action_match.group(1)
                count = extract_count_from_suffix(suffix)
                if count is not None:
                    cmd_text = f"baozi_lottery {count}"

        if count is None:
            # 兼容 event_data 中可能存在的 count 字段或参数字段
            raw_count = event_data.get("count")
            if isinstance(raw_count, (int, float, str)):
                count = self.__safe_int(raw_count, None, min_value=1)

        if count is None:
            count = 1

        if isinstance(event_data.get("count"), (int, float, str)) and count is not None:
            raw_count = self.__safe_int(event_data.get("count"), None, min_value=1)
            if raw_count is not None and raw_count != count:
                logger.debug(
                    f"Baozi命令参数不一致：text_count={count}, event_data.count={raw_count}, event_data={event_data}"
                )

        if count <= 0:
            count = 1

        if count % 10 != 0:
            msg = f"抽奖次数必须是 10 的整数倍，您输入的是 {count} 次。"
            self.post_message(
                mtype=NotificationType.Plugin,
                title="【Baozi自动抽奖助手】",
                text=msg
            )
            logger.warn(msg)
            return

        if count > 500:
            msg = f"命令参数超出限制，最多支持一次性抽奖 500 次，您输入的是 {count} 次。"
            self.post_message(
                mtype=NotificationType.Plugin,
                title="【Baozi自动抽奖助手】",
                text=msg
            )
            logger.warn(msg)
            return

        logger.info(f"收到Baozi抽奖命令：{cmd_text}，解析次数={count}")
        logger.info(f"执行Baozi抽奖：次数={count}")

        # 在后台执行抽奖任务
        threading.Thread(
            target=self.run_lottery_task,
            args=(count,),
            daemon=True
        ).start()

    # ------------------------------------------------------------------ 抽奖请求

    def __post_spin(self, count: int, cookie: str) -> Tuple[Optional[dict], Optional[str], str]:
        headers = {
            "accept": "application/json, text/javascript, */*; q=0.01",
            "accept-language": "zh-CN,zh;q=0.9",
            "cache-control": "no-cache",
            "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
            "origin": "https://p.t-baozi.cc",
            "pragma": "no-cache",
            "referer": self.REFERER,
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
            "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36 Edg/147.0.0.0",
            "x-requested-with": "XMLHttpRequest"
        }
        logger.info(f"准备请求 Baozi 抽奖接口：count={count}，url={self.SPIN_URL}")
        try:
            response = requests.post(
                self.SPIN_URL,
                headers=headers,
                cookies=self.__cookie_to_dict(cookie),
                data={"option": str(0)},
                timeout=30,
                verify=False
            )
        except requests.RequestException as err:
            return None, "request_failed", f"请求失败：{err}"

        text = response.text or ""
        logger.info(
            f"Baozi 抽奖接口 HTTP 响应：count={count}，status_code={response.status_code}，"
            f"content_type={response.headers.get('content-type')}"
        )
        if response.status_code in {401, 403}:
            logger.warn(f"Baozi 抽奖接口权限错误：count={count}，HTTP {response.status_code}，响应={text[:500]}")
            return None, "auth_failed", f"接口返回权限错误：HTTP {response.status_code}"
        try:
            data = response.json()
        except ValueError:
            logger.warn(
                f"Baozi 抽奖接口返回非 JSON：count={count}，HTTP={response.status_code}，"
                f"响应预览={text[:500]}"
            )
            if self.__is_auth_message(text):
                return None, "auth_failed", "接口返回 Cookie/权限类错误"
            return None, "request_failed", "接口返回非 JSON 响应"

        logger.info(f"Baozi 抽奖接口 JSON 响应：count={count}，data={str(data)[:500]}")
        if data.get("ret") != 0:
            message = str(data.get("msg") or "接口返回失败")
            logger.warn(f"Baozi 抽奖接口返回失败：count={count}，message={message}")
            if "今日剩余抽奖次数不足" in message:
                return data, "quota_exhausted", message
            if "不要重复点击" in message or "点击过于频繁" in message or "请稍后" in message:
                return data, "rate_limit", message
            if self.__is_auth_message(message):
                return data, "auth_failed", message
            return data, "request_failed", message

        logger.info(f"Baozi 抽奖接口请求成功：count={count}，返回 prize_text 长度={len(str(data.get('data', {}).get('prize_text', '')))}")
        # 解析 Baozi 的 prize_text 为 results 数组
        prize_text = data.get("data", {}).get("prize_text", "")
        results = self.__parse_prize_text(prize_text)
        if not prize_text:
            return None, "no_prize", "抽奖成功但无奖品信息，可能未执行抽奖"
        simulated_data = {"success": True, "results": results}
        return simulated_data, None, ""

    def __post_spin_with_retry(self, count: int, cookie: str, max_rate_retries: int = 8):
        """请求抽奖；遇到站点频率限制时原地重试，不消耗抽奖批次。"""
        retries = 0
        while True:
            data, error_kind, message = self.__post_spin(count=count, cookie=cookie)
            if error_kind != "rate_limit":
                return data, error_kind, message
            retries += 1
            if retries > max_rate_retries:
                return data, "request_failed", f"连续 {retries} 次触发站点频率限制：{message}"
            logger.warn(f"抽奖请求触发频率限制：{message}，第 {retries}/{max_rate_retries} 次重试（不消耗批次）")
            self.__sleep_for_rate_limit()

    @staticmethod
    def __parse_prize_text(prize_text: str) -> List[Dict[str, Any]]:
        results = []
        if not prize_text:
            return results
        # 按 <br/> 或 <br> 分割奖品
        prizes = re.split(r'<br\s*/?>', prize_text.strip())
        for prize in prizes:
            prize = prize.strip()
            if not prize:
                continue
            # 匹配格式：数量 次 类型 值 单位
            match = re.match(r'(\d+)\s*次\s*(.+?)\s*(\d+(?:\.\d+)?)\s*(.*)', prize)
            if match:
                count, prize_type, value_str, unit = match.groups()
                count = int(count)
                value = float(value_str) if '.' in value_str else int(value_str)
                # 模拟 results 数组，每个奖品重复 count 次
                for _ in range(count):
                    result_item = {
                        "prize": {"name": f"{prize_type} {value} {unit}".strip()},
                        "result": {
                            "status": "awarded",
                            "type": BaoziLottery.__map_prize_type(prize_type),
                            "value": value,
                            "unit": unit
                        }
                    }
                    results.append(result_item)
        return results

    @staticmethod
    def __map_prize_type(prize_type: str) -> str:
        prize_type_lower = prize_type.lower()
        if "魔力" in prize_type_lower:
            return "bonus"
        elif "上传" in prize_type_lower or "流量" in prize_type_lower:
            return "traffic"
        else:
            return "other"

    @staticmethod
    def __contains_vip_prize(data: dict) -> bool:
        for item in (data.get("results") or []):
            prize_name = str(item.get("prize", {}).get("name") or "").lower()
            if "vip" in prize_name:
                return True
        return False

    # ------------------------------------------------------------------ 站点数据

    def __fetch_lottery_info(self) -> Dict[str, Any]:
        cached = self.get_data("lottery_info_cache") or {}
        if isinstance(cached, dict) and cached.get("data"):
            if time.time() - self.__safe_float(cached.get("at"), 0) < self.INFO_CACHE_SECONDS:
                return cached["data"]

        info = {
            "current_magic": "-",
            "cost_per_spin": "-",
            "today_drawn": "-",
            "free_count": "-",
            "invite": "-",
            "temp_invite": "-",
            "prizes": [],
            "cookie_ok": False,
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "message": ""
        }
        cookie = (self._cookie or self.__get_site_cookie() or "").strip()
        if not cookie or "c_secure_pass=" not in cookie:
            info["message"] = "缺少 Baozi Cookie，无法读取抽奖信息"
            logger.warn("读取 Baozi 抽奖信息失败：缺少包含 c_secure_pass 的 Cookie")
            return info

        logger.info(f"准备请求 Baozi 抽奖页面：url={self.REFERER}")
        headers = {
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "accept-language": "zh-CN,zh;q=0.9",
            "cache-control": "no-cache",
            "pragma": "no-cache",
            "referer": self.REFERER,  # 使用抽奖页面作为Referer
            "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36"
        }
        try:
            response = requests.get(
                self.REFERER,
                headers=headers,
                cookies=self.__cookie_to_dict(cookie),
                timeout=30,
                verify=False
            )
        except requests.RequestException as err:
            info["message"] = f"读取抽奖页面失败：{err}"
            logger.error(f"读取 Baozi 抽奖页面请求异常：错误={err}")
            return info

        logger.info(
            f"Baozi 抽奖页面 HTTP 响应：status_code={response.status_code}，content_type={response.headers.get('content-type')}"
        )
        if response.status_code in {401, 403}:
            info["message"] = f"读取抽奖页面权限错误：HTTP {response.status_code}"
            logger.warn(f"读取 Baozi 抽奖页面权限错误：HTTP {response.status_code}")
            return info
        if response.status_code != 200:
            info["message"] = f"读取抽奖页面失败：HTTP {response.status_code}"
            logger.warn(f"读取 Baozi 抽奖页面失败：HTTP {response.status_code}，响应预览={response.text[:500]}")
            return info

        plain_text = self.__html_to_text(response.text or "")
        logger.debug(f"Baozi lottery page plain_text: {plain_text[:500]}")  # 记录前500字符用于调试
        if any(word in plain_text for word in ["Cookie失效", "非法访问", "请先登录", "未登录"]):
            info["message"] = "抽奖页面返回登录/权限提示，请检查 Cookie"
            logger.warn(f"读取 Baozi 抽奖页面返回登录/权限提示，页面文本预览={plain_text[:500]}")
            return info

        info["current_magic"] = self.__extract_number_after_label(plain_text, "当前用户拥有魔力")
        info["cost_per_spin"] = self.__extract_number_after_label(plain_text, "每次抽奖需要魔力")
        drawn = self.__extract_number_after_label(plain_text, "今日已抽")
        info["free_count"] = self.__extract_number_after_label(plain_text, "免费次数")
        if "/" in drawn:
            left, right = [item.strip() for item in drawn.split("/", 1)]
            info["today_drawn"] = f"{left} / {right}"
        else:
            info["today_drawn"] = drawn
        invite_match = re.search(r"当前可用：邀请\s*(\d+)\s*枚，临时邀请\s*(\d+)\s*枚", plain_text)
        if invite_match:
            info["invite"] = invite_match.group(1)
            info["temp_invite"] = invite_match.group(2)
        info["prizes"] = self.__parse_prizes(response.text or "")
        info["cookie_ok"] = info["current_magic"] not in ("-", "", None)
        logger.info(
            f"Baozi 抽奖页面解析结果：current_magic={info['current_magic']}，cost_per_spin={info['cost_per_spin']}，"
            f"invite={info['invite']}，temp_invite={info['temp_invite']}，prizes={len(info['prizes'])}"
        )
        self.save_data("lottery_info_cache", {"data": info, "at": time.time()})
        return info

    def __fetch_winning_records(self, limit: int = 20) -> Tuple[List[Dict[str, Any]], int]:
        cookie = (self._cookie or self.__get_site_cookie() or "").strip()
        if not cookie or "c_secure_pass=" not in cookie:
            return [], 0
        headers = {
            "accept": "application/json, text/javascript, */*; q=0.01",
            "accept-language": "zh-CN,zh;q=0.9",
            "referer": self.REFERER,
            "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36",
            "x-requested-with": "XMLHttpRequest"
        }
        try:
            response = requests.get(
                self.RECORDS_URL,
                params={"__format": "data-table", "start": 0, "length": limit},
                headers=headers,
                cookies=self.__cookie_to_dict(cookie),
                timeout=20,
                verify=False
            )
            if response.status_code != 200:
                logger.debug(f"读取 Baozi 抽奖记录失败：HTTP {response.status_code}")
                return [], 0
            data = response.json()
        except (requests.RequestException, ValueError) as err:
            logger.debug(f"读取 Baozi 抽奖记录异常：{err}")
            return [], 0
        rows = data.get("data") or []
        total = self.__safe_int(data.get("recordsTotal"), 0)
        return rows if isinstance(rows, list) else [], total

    @staticmethod
    def __js_unescape(text: str) -> str:
        """还原 JS 单引号字符串里的转义：\\uXXXX → 字符，\\\\ → \\。"""
        out = []
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == "\\" and i + 1 < n:
                nxt = text[i + 1]
                if nxt == "\\":
                    out.append("\\")
                    i += 2
                    continue
                if nxt == "'":
                    out.append("'")
                    i += 2
                    continue
                if nxt == "u" and i + 5 < n:
                    try:
                        out.append(chr(int(text[i + 2:i + 6], 16)))
                        i += 6
                        continue
                    except ValueError:
                        pass
                out.append(nxt)
                i += 2
                continue
            out.append(ch)
            i += 1
        return "".join(out)

    @classmethod
    def __parse_prizes(cls, html: str) -> List[Dict[str, Any]]:
        match = re.search(r"let\s+prizes\s*=\s*JSON\.parse\('(.*?)'\)", html, re.S)
        if not match:
            return []
        raw = match.group(1)
        try:
            prizes = json.loads(cls.__js_unescape(raw))
        except (ValueError, TypeError) as err:
            logger.debug(f"解析 Baozi 奖品池失败：{err}")
            return []
        result = []
        for item in prizes if isinstance(prizes, list) else []:
            if not isinstance(item, dict):
                continue
            type_text = str(item.get("typeText") or "").strip()
            amount_text = str(item.get("amountText") or "").strip()
            label = f"{type_text} {amount_text}".strip() or str(item.get("name") or "")
            prob = item.get("probability_real") or "0"
            result.append({
                "label": label,
                "probability": str(prob).replace("%", ""),
            })
        return result

    # ------------------------------------------------------------------ 统计

    def __build_today_stats(self, records: List[Dict[str, Any]]) -> Dict[str, Any]:
        today = datetime.now().strftime("%Y-%m-%d")
        spins = 0
        bonus = 0.0
        traffic = 0.0
        vip = 0
        signcard = 0
        prize_counter: Counter = Counter()
        for record in records:
            record_date = str(record.get("date") or "")[:10]
            if record_date != today:
                continue
            spins += self.__safe_int(record.get("ten_requests"), 0) * 10
            bonus += self.__safe_float(record.get("bonus"), 0)
            traffic += self.__safe_float(record.get("traffic"), 0)
            for name, count in (record.get("prize_summary") or {}).items():
                prize_counter[name] += self.__safe_int(count, 0)
        for name, count in prize_counter.items():
            lowered = name.lower()
            if "vip" in lowered:
                vip += count
            if "补签" in name:
                signcard += count
        net = bonus - spins * self.COST_PER_SPIN
        return {
            "spins": spins,
            "bonus": self.__normalize_number(bonus),
            "traffic": self.__normalize_number(traffic),
            "vip": vip,
            "signcard": signcard,
            "net_bonus": self.__normalize_number(net),
            "prize_items": self.__summary_to_items(prize_counter),
        }

    def __build_total_stats(self, records: List[Dict[str, Any]], site_total: int) -> Dict[str, Any]:
        spins = 0
        bonus = 0.0
        traffic = 0.0
        vip = 0
        for record in records:
            spins += self.__safe_int(record.get("ten_requests"), 0) * 10
            bonus += self.__safe_float(record.get("bonus"), 0)
            traffic += self.__safe_float(record.get("traffic"), 0)
            for name, count in (record.get("prize_summary") or {}).items():
                if "vip" in name.lower():
                    vip += self.__safe_int(count, 0)
        return {
            "site_total": site_total,
            "spins": spins,
            "bonus": self.__normalize_number(bonus),
            "traffic": self.__normalize_number(traffic),
            "vip": vip,
        }

    # ------------------------------------------------------------------ 结果处理

    def __merge_response(self, task: Dict[str, Any], data: dict, request_count: int):
        if request_count == 10:
            task["ten_requests"] += 1
        else:
            task["one_requests"] += 1
        results = data.get("results") or []
        task["completed_count"] += len(results)
        logger.info(
            f"合并抽奖结果：本次请求 count={request_count}，返回结果数量={len(results)}，"
            f"累计完成={task['completed_count']}"
        )

        for index, item in enumerate(results, 1):
            prize = item.get("prize") or {}
            prize_name = str(prize.get("name") or "未知奖品")
            task["prize_summary"][prize_name] += 1
            result = item.get("result") or {}
            logger.info(
                f"抽奖结果明细：本次第 {index} 条，奖品={prize_name}，原始结果={result}"
            )
            if result.get("status") != "awarded":
                logger.info(f"抽奖结果未发放奖励：奖品={prize_name}，status={result.get('status')}")
                continue
            task["winning_summary"][prize_name] += 1

            reward_type = str(result.get("type") or "")
            unit = str(result.get("unit") or "")
            value = self.__safe_float(result.get("value"), 0)
            marker = f"{reward_type} {unit} {prize_name}".lower()
            if reward_type == "bonus":
                task["bonus"] += value
                logger.info(f"累计魔力奖励：本次={value}，累计={task['bonus']}")
            elif any(word in marker for word in ["upload", "traffic", "上传", "流量", "gb", "mb", "tb"]):
                traffic_value = self.__traffic_to_gb(value, unit, prize_name)
                task["traffic"] += traffic_value
                logger.info(f"累计流量奖励：本次={traffic_value} GB，累计={task['traffic']} GB")
            else:
                display = prize_name
                if value:
                    display = f"{prize_name} x {self.__format_number(value)}"
                task["other_rewards"][display] += 1
                logger.info(f"累计其他奖励：{display}，累计次数={task['other_rewards'][display]}")

    def __finish_task(self, result: Dict[str, Any]):
        result["date"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        result["status_text"] = self.__status_text(result.get("status"))
        result["bonus"] = self.__normalize_number(result.get("bonus", 0))
        result["traffic"] = self.__normalize_number(result.get("traffic", 0))
        result["traffic_text"] = f"{result['traffic']} GB"
        result["other_text"] = self.__counter_to_text(result.get("other_rewards") or {})
        result["prize_text"] = self.__counter_to_text(result.get("prize_summary") or {})
        logger.info(f"抽奖任务最终结果：status={result.get('status_text')}，completed={result.get('completed_count')}，bonus={result.get('bonus')}，traffic={result.get('traffic')} GB")
        self.__save_record(result)
        self.__set_last_manual(
            "抽奖任务",
            result.get("status") == "completed",
            f"{result.get('status_text')}：抽奖 {self.__safe_int(result.get('ten_requests'), 0) * 10} 次，"
            f"魔力 +{self.__format_number(result.get('bonus') or 0)}，流量 +{result.get('traffic')} GB"
        )
        if self._notify:
            self.__send_notification(result)
        else:
            logger.info("抽奖任务通知未发送：发送通知开关未开启")

    def __send_notification(self, result: Dict[str, Any]):
        title = "【Baozi自动抽奖助手】"
        text = (
            f"任务概况：目标抽奖 {result.get('target_count')} 次，实际抽奖 {result.get('ten_requests') * 10} 次，中奖次数 {result.get('completed_count')} 次。\n"
            f"奖品名称汇总：\n{result.get('prize_text') or '无'}\n\n"
            f"状态：{result.get('status_text') or self.__status_text(result.get('status'))}\n"
            f"说明：{result.get('message')}"
        )
        logger.info(f"准备发送抽奖任务通知：title={title}，text={text}")
        self.post_message(mtype=NotificationType.Plugin, title=title, text=text)

    def __save_record(self, record: Dict[str, Any]):
        stored = self.__get_records()
        serializable = record.copy()
        serializable["prize_summary"] = dict(serializable.get("prize_summary") or {})
        serializable["winning_summary"] = dict(serializable.get("winning_summary") or {})
        serializable["other_rewards"] = dict(serializable.get("other_rewards") or {})
        stored.insert(0, serializable)
        self.save_data("records", stored[:self.MAX_HISTORY])
        logger.info(f"抽奖历史记录已保存：当前保存条数={min(len(stored), self.MAX_HISTORY)}")

    def __get_records(self) -> List[Dict[str, Any]]:
        records = self.get_data("records") or []
        return records if isinstance(records, list) else []

    def __build_recent_prize_summary(self, records: List[Dict[str, Any]]) -> Tuple[List[dict], List[dict]]:
        today = datetime.now().strftime("%Y-%m-%d")
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        buckets = {
            today: Counter(),
            yesterday: Counter()
        }
        for record in records:
            record_date = str(record.get("date") or "")[:10]
            if record_date not in buckets:
                continue
            prize_summary = record.get("prize_summary") or {}
            for name, count in prize_summary.items():
                buckets[record_date][name] += count

        return (
            self.__summary_to_items(buckets[today]),
            self.__summary_to_items(buckets[yesterday])
        )

    @staticmethod
    def __summary_to_items(counter: Counter) -> List[dict]:
        if not counter:
            return [{"name": "无抽奖记录", "count": ""}]
        return [
            {"name": name, "count": count}
            for name, count in sorted(counter.items(), key=lambda item: item[1], reverse=True)
        ]

    # ------------------------------------------------------------------ 通用

    def __get_site_cookie(self) -> str:
        try:
            site = SiteOper().get_by_domain(self.SITE_DOMAIN)
            return (site.cookie or "").strip() if site else ""
        except Exception as err:
            logger.debug(f"读取 Baozi 站点 Cookie 失败：{err}")
            return ""

    @staticmethod
    def __html_to_text(content: str) -> str:
        text = re.sub(r"<(script|style).*?</\1>", " ", content, flags=re.IGNORECASE | re.DOTALL)
        text = re.sub(r"<[^>]+>", " ", text)
        text = unescape(text)
        return re.sub(r"\s+", " ", text).strip()

    @staticmethod
    def __extract_number_after_label(text: str, label: str) -> str:
        match = re.search(re.escape(label) + r"\s*[:：]?\s*([\d.]+)", text)
        return match.group(1).strip() if match else "-"

    @staticmethod
    def __cookie_to_dict(cookie: str) -> Dict[str, str]:
        cookies = {}
        for item in (cookie or "").split(";"):
            if "=" not in item:
                continue

            key, value = item.split("=", 1)
            key = key.strip()
            if key:
                cookies[key] = value.strip()
        return cookies

    @staticmethod
    def __new_result(status: str = "running", message: str = "", target_count: int = 0,
                     planned_ten: int = 0, planned_one: int = 0) -> Dict[str, Any]:
        return {
            "date": "",
            "status": status,
            "status_text": BaoziLottery.__status_text(status),
            "message": message,
            "target_count": target_count,
            "planned_ten": planned_ten,
            "planned_one": planned_one,
            "completed_count": 0,
            "ten_requests": 0,
            "one_requests": 0,
            "bonus": 0,
            "traffic": 0,
            "traffic_text": "0 GB",
            "other_rewards": defaultdict(int),
            "other_text": "",
            "prize_summary": Counter(),
            "winning_summary": Counter(),
            "prize_text": ""
        }

    @staticmethod
    def __status_text(status: str) -> str:
        return {
            "completed": "已完成",
            "quota_exhausted": "次数不足",
            "auth_failed": "Cookie失效",
            "failed": "执行失败",
            "running": "执行中",
            "stopped": "已停止",
        }.get(status or "", status or "未知")

    @staticmethod
    def __is_auth_message(message: str) -> bool:
        lowered = (message or "").lower()
        return any(word in lowered for word in ["cookie", "非法访问", "未登录", "登录", "权限", "auth"])

    @staticmethod
    def __sleep_between_requests():
        delay = random.randint(8, 15)
        logger.info(f"抽奖请求间隔等待：{delay} 秒")
        time.sleep(delay)

    @staticmethod
    def __sleep_for_rate_limit():
        delay = random.randint(15, 30)
        logger.warn(f"抽奖请求触发频率限制，等待 {delay} 秒后重试")
        time.sleep(delay)

    @staticmethod
    def __safe_int(value: Any, default: int, min_value: Optional[int] = None) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError):
            number = default
        if number is None:
            return 0
        if min_value is not None:
            number = max(number, min_value)
        return number

    @staticmethod
    def __safe_float(value: Any, default: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def __traffic_to_gb(value: float, unit: str, prize_name: str) -> float:
        marker = f"{unit} {prize_name}".lower()
        if "tb" in marker:
            return value * 1024
        if "mb" in marker:
            return value / 1024
        return value

    @staticmethod
    def __normalize_number(value: Any) -> float:
        number = BaoziLottery.__safe_float(value, 0)
        return int(number) if number.is_integer() else round(number, 4)

    @staticmethod
    def __format_number(value: Any) -> str:
        number = BaoziLottery.__safe_float(value, 0)
        if number.is_integer():
            return f"{int(number):,}"
        return f"{round(number, 1):,}"

    @staticmethod
    def __format_thousands(value: Any) -> str:
        number = BaoziLottery.__safe_int(value, 0)
        return f"{number:,}"

    @staticmethod
    def __format_duration(seconds: int) -> str:
        seconds = max(0, int(seconds))
        if seconds < 60:
            return f"{seconds} 秒"
        minutes = seconds // 60
        if minutes < 60:
            return f"{minutes} 分钟"
        return f"{minutes // 60} 小时 {minutes % 60} 分"

    @staticmethod
    def __counter_to_text(counter: Dict[str, int]) -> str:
        if not counter:
            return ""
        return "\n".join(
            f"{name} x {count}"
            for name, count in sorted(counter.items(), key=lambda item: item[1], reverse=True)
        )
