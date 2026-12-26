#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Clash 节点优选 —— macOS 菜单栏程序入口。"""

from __future__ import annotations

import atexit
import datetime as _dt
import json
import logging
import signal
import subprocess
import sys
import traceback
from pathlib import Path
from typing import Any, Optional

import rumps

from engine import (
    APP_VERSION,
    INTERVAL_OPTIONS,
    MARGIN_OPTIONS,
    PAYLOAD_OPTIONS,
    SCAN_MODE_FULL,
    SCAN_MODE_SMART,
    SMART_BUDGET_OPTIONS,
    SpeedSelectorEngine,
    app_home,
    log_path,
)

RUNNING_PHASES = ("connecting", "latency", "speed", "switching")
MENUBAR_ICON_NAME = "menubarTemplate.png"


def _resource_path(relative: str) -> Optional[Path]:
    """在源码运行和 PyInstaller 打包两种环境下定位资源文件。"""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / relative)
        candidates.append(Path(meipass) / "assets" / Path(relative).name)
    here = Path(__file__).resolve().parent
    candidates.append(here / relative)
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        candidates.append(exe.parent.parent / "Resources" / relative)
        candidates.append(exe.parent.parent / "Resources" / "assets" / Path(relative).name)
    for path in candidates:
        if path.exists():
            return path
    return None


def _short(text: Any, limit: int = 46) -> str:
    value = "" if text is None else str(text)
    if len(value) <= limit:
        return value
    return value[: max(1, limit - 1)] + "…"


def _speed_title(value: float) -> str:
    if value >= 100:
        return f"{value:.0f}M"
    return f"{value:.1f}M"


def _clear_submenu(item: rumps.MenuItem) -> None:
    """清空子菜单，并清理 rumps 内部的回调注册表，避免长期运行时累积旧菜单项。"""
    if getattr(item, "_menu", None) is None:
        return
    try:
        from rumps.rumps import NSApp

        registry = getattr(NSApp, "_ns_to_py_and_callback", None)
        if isinstance(registry, dict):
            for child in list(item.values()):
                menuitem = getattr(child, "_menuitem", None)
                if menuitem is not None:
                    registry.pop(menuitem, None)
    except Exception:
        pass
    try:
        item.clear()
    except Exception:
        pass


class ClashSpeedSelectorApp(rumps.App):
    def __init__(self) -> None:
        self.home = app_home()
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "logs").mkdir(parents=True, exist_ok=True)
        self._ui_prefs = self._load_ui_prefs()
        # 默认只在菜单栏显示图标；文字显示可在菜单里切换
        self._show_menubar_text = bool(self._ui_prefs.get("menubar_text", False))
        icon_file = _resource_path(f"assets/{MENUBAR_ICON_NAME}")
        super().__init__(
            "ClashSpeedSelector",
            title="Clash 优选" if icon_file is None else "",
            icon=None if icon_file is None else str(icon_file),
            template=True if icon_file is not None else None,
            quit_button=None,
        )
        self.log = logging.getLogger("app")
        self._last_tooltip = ""
        self._quitting = False
        self._poll_count = 0
        self._last_version = -1
        self._profiles_sig: Optional[tuple[Any, ...]] = None
        self._results_sig: Optional[tuple[Any, ...]] = None
        self._submenu_sig: Optional[tuple[Any, ...]] = None

        self.engine = SpeedSelectorEngine(home=self.home, console_log=False)
        atexit.register(self._safe_stop_engine)

        # 顶部状态（不可点击）
        self.profile_item = rumps.MenuItem("Profile：—")
        self.group_item = rumps.MenuItem("生效分组：—")
        self.node_item = rumps.MenuItem("当前节点：—")
        self.last_item = rumps.MenuItem("上次测速：尚未完成")
        self.best_item = rumps.MenuItem("本轮最快：—")
        self.data_item = rumps.MenuItem("本轮流量：—")
        self.warn_item = rumps.MenuItem("注意：")
        self.warn_item.hidden = True

        # 操作项
        self.test_now_item = rumps.MenuItem("立即测速", callback=self._on_test_now)
        self.full_scan_item = rumps.MenuItem("立即全量测速（本轮测全部节点）", callback=self._on_full_scan)
        self.pause_item = rumps.MenuItem("暂停自动优选", callback=self._on_pause)
        self.profile_input_item = rumps.MenuItem("输入当前 Profile…", callback=self._on_input_profile)
        self.profile_menu_item = rumps.MenuItem("选择 Profile")
        self.results_menu_item = rumps.MenuItem("本轮测速结果")
        self.scan_mode_menu_item = rumps.MenuItem("测速模式")
        self.budget_menu_item = rumps.MenuItem("每轮抽样数量")
        self.payload_menu_item = rumps.MenuItem("测速数据量")
        self.margin_menu_item = rumps.MenuItem("切换门槛")
        self.interval_menu_item = rumps.MenuItem("测速间隔")
        self.menubar_menu_item = rumps.MenuItem("菜单栏显示")
        self.open_log_item = rumps.MenuItem("打开运行日志", callback=self._on_open_log)
        self.open_folder_item = rumps.MenuItem("打开配置文件夹", callback=self._on_open_folder)
        self.quit_item = rumps.MenuItem("退出", callback=self._on_quit)

        self._scan_mode_items: list[tuple[str, rumps.MenuItem]] = []
        self._budget_items: list[tuple[int, rumps.MenuItem]] = []
        self._payload_items: list[tuple[str, int, rumps.MenuItem]] = []
        self._margin_items: list[tuple[str, float, rumps.MenuItem]] = []
        self._interval_items: list[tuple[str, int, rumps.MenuItem]] = []
        self._menubar_items: list[tuple[bool, rumps.MenuItem]] = []

        self._build_setting_submenus()
        self._rebuild_profile_menu([], None, False)
        self._rebuild_results_menu([])

        self.menu = [
            self.profile_item,
            self.group_item,
            self.node_item,
            self.last_item,
            self.best_item,
            self.data_item,
            self.warn_item,
            rumps.separator,
            self.test_now_item,
            self.full_scan_item,
            self.pause_item,
            rumps.separator,
            self.profile_input_item,
            self.profile_menu_item,
            self.results_menu_item,
            rumps.separator,
            self.scan_mode_menu_item,
            self.budget_menu_item,
            self.payload_menu_item,
            self.margin_menu_item,
            self.interval_menu_item,
            self.menubar_menu_item,
            rumps.separator,
            self.open_log_item,
            self.open_folder_item,
            rumps.separator,
            self.quit_item,
        ]

        self._poll_timer = rumps.Timer(self._on_poll, 0.35)
        self._poll_timer.start()
        try:
            signal.signal(signal.SIGTERM, self._on_signal)
            signal.signal(signal.SIGINT, self._on_signal)
        except Exception:
            pass
        self.engine.start()
        self.log.info("菜单栏程序启动，版本 %s，数据目录 %s", APP_VERSION, self.home)
        self._refresh_ui(force=True)

    # ----- 子菜单构建 -------------------------------------------------------

    def _build_setting_submenus(self) -> None:
        # 测速模式：智能抽样（省时省流） / 全量测速
        for label, value in (
            ("智能抽样 · 省时省流（推荐）", SCAN_MODE_SMART),
            ("全量测速 · 每轮测全部节点", SCAN_MODE_FULL),
        ):
            item = rumps.MenuItem(label, callback=lambda sender, v=value: self._on_set_scan_mode(v))
            self._scan_mode_items.append((value, item))
            self.scan_mode_menu_item.add(item)

        for label, value in SMART_BUDGET_OPTIONS:
            item = rumps.MenuItem(label, callback=lambda sender, v=value: self._on_set_budget(v))
            self._budget_items.append((value, item))
            self.budget_menu_item.add(item)

        for label, value in PAYLOAD_OPTIONS:
            item = rumps.MenuItem(label, callback=lambda sender, v=value: self._on_set_payload(v))
            self._payload_items.append((label, value, item))
            self.payload_menu_item.add(item)

        for label, value in MARGIN_OPTIONS:
            item = rumps.MenuItem(label, callback=lambda sender, v=value: self._on_set_margin(v))
            self._margin_items.append((label, value, item))
            self.margin_menu_item.add(item)

        for label, value in INTERVAL_OPTIONS:
            item = rumps.MenuItem(label, callback=lambda sender, v=value: self._on_set_interval(v))
            self._interval_items.append((label, value, item))
            self.interval_menu_item.add(item)

        for label, value in (("仅显示图标", False), ("图标 + 速度文字", True)):
            item = rumps.MenuItem(label, callback=lambda sender, v=value: self._on_set_menubar_text(v))
            self._menubar_items.append((value, item))
            self.menubar_menu_item.add(item)

    def _rebuild_profile_menu(self, names: list[str], profile: Optional[str], manual: bool) -> None:
        sig = (tuple(names), profile, manual)
        if sig == self._profiles_sig:
            return
        self._profiles_sig = sig
        _clear_submenu(self.profile_menu_item)
        auto_item = rumps.MenuItem("自动跟随 Clash 当前 Profile", callback=self._on_auto_profile)
        auto_item.state = 0 if manual else 1
        self.profile_menu_item.add(auto_item)
        if not names:
            self.profile_menu_item.add(rumps.MenuItem("（未读取到 Profile 列表）"))
            return
        for name in names:
            item = rumps.MenuItem(name, callback=lambda sender, n=name: self._on_choose_profile(n))
            item.state = 1 if (manual and name == profile) else 0
            self.profile_menu_item.add(item)

    def _rebuild_results_menu(self, results: list[dict[str, Any]]) -> None:
        chosen = self.engine.snapshot().get("chosen") if results else None
        sig = tuple(
            (
                r.get("name"),
                r.get("status"),
                round(float(r.get("speed_mbps") or 0.0), 1),
                r.get("note"),
            )
            for r in results
        ) + (chosen,)
        if sig == self._results_sig:
            return
        self._results_sig = sig
        _clear_submenu(self.results_menu_item)
        if not results:
            self.results_menu_item.add(rumps.MenuItem("暂无测速结果"))
            return

        rank = {"ok": 0, "speed_failed": 1, "skipped": 2, "offline": 3, "missing": 4}

        def sort_key(r: dict[str, Any]) -> tuple[Any, ...]:
            latency = r.get("latency_ms")
            return (
                rank.get(str(r.get("status")), 9),
                -float(r.get("speed_mbps") or 0.0),
                latency if isinstance(latency, (int, float)) else 10**9,
                str(r.get("name") or ""),
            )

        for r in sorted(results, key=sort_key):
            status = str(r.get("status") or "")
            name = str(r.get("name") or "")
            speed = float(r.get("speed_mbps") or 0.0)
            latency = r.get("latency_ms")
            if status == "ok":
                lat_text = f"{int(latency)}ms" if isinstance(latency, (int, float)) else "—"
                title = f"{speed:.1f} Mbps · {lat_text} · {name}"
                item = rumps.MenuItem(title)
                item.state = 1 if r.get("name") == chosen else 0
            elif status == "offline":
                item = rumps.MenuItem(f"离线 · {name}")
            elif status == "speed_failed":
                note = _short(r.get("note") or "测速失败", 24)
                item = rumps.MenuItem(f"失败（{note}） · {name}")
            elif status == "skipped":
                note = str(r.get("note") or "")
                label = "未抽中" if "抽样" in note else "跳过"
                item = rumps.MenuItem(f"{label} · {name}")
            else:
                item = rumps.MenuItem(f"未定义 · {name}")
            self.results_menu_item.add(item)

    # ----- 定时刷新 ---------------------------------------------------------

    def _on_poll(self, sender: Any) -> None:
        if self._quitting:
            return
        try:
            self._poll_count += 1
            # 每 ~2 秒检查一次 Clash Verge 当前 Profile 是否切换
            if self._poll_count % 6 == 0:
                self.engine.poll_profile_change()
            self._refresh_ui()
        except Exception:
            self.log.error("界面刷新异常：\n%s", traceback.format_exc())

    def _refresh_ui(self, force: bool = False) -> None:
        snap = self.engine.snapshot()
        version = int(snap.get("version") or 0)
        if not force and version == self._last_version:
            return
        self._last_version = version
        settings = snap.get("settings") or {}

        phase = str(snap.get("phase") or "idle")
        paused = bool(snap.get("paused"))
        running = phase in RUNNING_PHASES
        profile = snap.get("profile")
        manual = bool(snap.get("manual"))
        group = snap.get("group")
        chosen = snap.get("chosen")
        best = snap.get("best")
        chosen_speed = float(snap.get("chosen_speed") or 0.0)
        best_speed = float(snap.get("best_speed") or 0.0)
        last_time = snap.get("last_cycle_time")
        progress_done = int(snap.get("progress_done") or 0)
        progress_total = int(snap.get("progress_total") or 0)
        progress_node = snap.get("progress_node")

        # Profile / 分组 / 当前节点
        profile_line = f"Profile：{profile or '未识别'}（{'手动' if manual else '自动'}）"
        self.profile_item.title = profile_line
        self.group_item.title = f"生效分组：{group}" if group else "生效分组：—"

        current_node = snap.get("current_after") or snap.get("current_before")
        self.node_item.title = f"当前节点：{current_node or '—'}"

        # 进度 / 上次结果
        if running:
            if phase == "connecting":
                last_text = "正在连接 Clash…"
            elif phase == "latency":
                last_text = f"正在筛选可用节点…（共 {progress_total} 个）"
            elif phase == "speed":
                if progress_node:
                    last_text = f"正在测速 {progress_done}/{progress_total}：{_short(progress_node, 26)}"
                else:
                    last_text = f"正在测速 {progress_done}/{progress_total}"
            else:
                last_text = f"正在切换：{_short(progress_node, 30)}"
        elif last_time:
            time_text = _dt.datetime.fromtimestamp(float(last_time)).strftime("%H:%M:%S")
            last_text = f"上次测速：{chosen_speed:.1f} Mbps · {time_text}"
        elif paused:
            last_text = "状态：已暂停自动测速"
        else:
            last_text = "上次测速：尚未完成"
        self.last_item.title = last_text

        if last_time and best:
            if best == chosen:
                best_text = f"本轮最快：{_short(best, 36)}"
            else:
                best_text = f"本轮最快：{_short(best, 24)} {best_speed:.1f} Mbps（保持当前）"
        else:
            best_text = "本轮最快：—"
        self.best_item.title = best_text

        if last_time:
            tested_now = int(snap.get("tested_count") or 0)
            total_now = int(snap.get("candidates_total") or 0)
            live_now = int(snap.get("live_count") or 0)
            if str(snap.get("scan_mode") or "") == SCAN_MODE_SMART:
                tested_text = f"已测 {tested_now}/{total_now}（智能抽样）"
            else:
                tested_text = f"已测 {tested_now}/{total_now}"
            data_text = (
                f"本轮流量：{float(snap.get('data_bytes') or 0) / 1_000_000:.1f} MB · "
                f"用时 {float(snap.get('elapsed') or 0):.0f}s · "
                f"{tested_text} · {live_now} 个在线"
            )
        else:
            data_text = "本轮流量：—"
        self.data_item.title = data_text

        # 错误 / 注意提示
        error_text = snap.get("last_error")
        warning_text = snap.get("warning")
        if error_text:
            self.warn_item.title = "错误：" + _short(error_text, 76)
            self.warn_item.hidden = False
        elif warning_text:
            self.warn_item.title = "注意：" + _short(warning_text, 76)
            self.warn_item.hidden = False
        else:
            self.warn_item.hidden = True

        # 菜单栏标题：默认只显示图标，可选显示状态文字
        if paused:
            status_title = "优选 · 已暂停"
        elif running:
            status_title = "测速中"
        elif phase == "done" and chosen_speed > 0:
            status_title = f"优选 {_speed_title(chosen_speed)}"
        else:
            status_title = "Clash 优选"
        title = status_title if self._show_menubar_text else ""
        if self.title != title:
            self.title = title
        # 仅显示图标时，把状态放到鼠标悬停提示里
        tooltip = status_title if not self._show_menubar_text else ""
        if tooltip != self._last_tooltip:
            try:
                nsapp = getattr(self, "_nsapp", None)
                nsitem = getattr(nsapp, "nsstatusitem", None)
                if nsitem is not None:
                    nsitem.setToolTip_(tooltip)
                    self._last_tooltip = tooltip
            except Exception:
                pass

        # 暂停/继续
        self.pause_item.title = "继续自动优选" if paused else "暂停自动优选"

        # 设置勾选项
        scan_mode_now = str(settings.get("scan_mode") or SCAN_MODE_SMART)
        for value, item in self._scan_mode_items:
            item.state = 1 if value == scan_mode_now else 0
        budget_now = int(settings.get("smart_budget") or 8)
        for value, item in self._budget_items:
            item.state = 1 if value == budget_now else 0
        # 只有智能抽样模式才需要“每轮抽样数量”
        self.budget_menu_item.hidden = scan_mode_now != SCAN_MODE_SMART
        payload_now = int(settings.get("payload_bytes") or 0)
        for _label, value, item in self._payload_items:
            item.state = 1 if value == payload_now else 0
        margin_now = float(settings.get("switch_margin_percent") or 0.0)
        for _label, value, item in self._margin_items:
            item.state = 1 if abs(value - margin_now) < 0.01 else 0
        interval_now = int(settings.get("interval_seconds") or 0)
        for _label, value, item in self._interval_items:
            item.state = 1 if value == interval_now else 0
        for value, item in self._menubar_items:
            item.state = 1 if value == self._show_menubar_text else 0

        # 子菜单
        self._rebuild_profile_menu(list(snap.get("profiles") or []), profile, manual)
        self._rebuild_results_menu(list(snap.get("results") or []))

    # ----- 菜单动作 ---------------------------------------------------------

    def _on_test_now(self, sender: Any) -> None:
        self.engine.trigger_now()

    def _on_full_scan(self, sender: Any) -> None:
        self.engine.trigger_full_scan()

    def _on_set_scan_mode(self, value: str) -> None:
        self.engine.update_settings(scan_mode=value)
        self._refresh_ui(force=True)

    def _on_set_budget(self, value: int) -> None:
        self.engine.update_settings(smart_budget=value)
        self._refresh_ui(force=True)

    def _on_pause(self, sender: Any) -> None:
        snap = self.engine.snapshot()
        self.engine.set_paused(not bool(snap.get("paused")))
        self._refresh_ui(force=True)

    def _on_set_payload(self, value: int) -> None:
        self.engine.update_settings(payload_bytes=value)
        self._refresh_ui(force=True)

    def _on_set_margin(self, value: float) -> None:
        self.engine.update_settings(switch_margin_percent=value)
        self._refresh_ui(force=True)

    def _on_set_interval(self, value: int) -> None:
        self.engine.update_settings(interval_seconds=value)
        self._refresh_ui(force=True)

    def _load_ui_prefs(self) -> dict[str, Any]:
        path = self.home / "ui.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_ui_prefs(self) -> None:
        try:
            (self.home / "ui.json").write_text(
                json.dumps(self._ui_prefs, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            self.log.warning("保存界面设置失败：%s", exc)

    def _on_set_menubar_text(self, value: bool) -> None:
        value = bool(value)
        if value == self._show_menubar_text:
            return
        self._show_menubar_text = value
        self._ui_prefs["menubar_text"] = value
        self._save_ui_prefs()
        self.log.info("菜单栏显示模式切换为：%s", "图标 + 速度文字" if value else "仅显示图标")
        self._refresh_ui(force=True)

    def _apply_manual_profile(self, name: str) -> None:
        try:
            applied = self.engine.set_manual_profile(name)
        except Exception as exc:
            rumps.alert(title="无法使用该 Profile", message=str(exc))
            return
        snap = self.engine.snapshot()
        active = snap.get("active_profile")
        if active and applied != active:
            rumps.alert(
                title="Profile 名称与当前激活项不一致",
                message=(
                    f"已指定「{applied}」，但 Clash Verge 当前激活的 Profile 是「{active}」。\n\n"
                    "请确认已在 Clash Verge 中切换订阅并等待内核重启完成。\n"
                    "程序会按 Clash 实际生效的分组继续处理，并在你下次切换订阅后自动跟随。"
                ),
            )
        self._refresh_ui(force=True)

    def _on_input_profile(self, sender: Any) -> None:
        snap = self.engine.snapshot()
        names = list(snap.get("profiles") or [])
        current = str(snap.get("profile") or "")
        hint = "、".join(names) if names else "（尚未读取到 Profile 列表）"
        window = rumps.Window(
            title="输入当前 Profile",
            message=(
                "请输入你在 Clash Verge 中正在使用的 Profile 名称：\n\n"
                f"现有 Profile：{hint}"
            ),
            default_text=current,
            ok="使用此 Profile",
            cancel="取消",
            dimensions=(360, 64),
        )
        response = window.run()
        if not response.clicked:
            return
        name = (response.text or "").strip()
        if not name:
            return
        self._apply_manual_profile(name)

    def _on_choose_profile(self, name: str) -> None:
        self._apply_manual_profile(name)

    def _on_auto_profile(self, sender: Any) -> None:
        try:
            self.engine.set_auto_profile()
        except Exception as exc:
            rumps.alert(title="操作失败", message=str(exc))
            return
        self._refresh_ui(force=True)

    def _on_open_log(self, sender: Any) -> None:
        path = log_path()
        if not path.exists():
            rumps.alert(title="日志文件不存在", message=str(path))
            return
        try:
            subprocess.Popen(["open", "-t", str(path)])
        except Exception as exc:
            rumps.alert(title="无法打开日志", message=str(exc))

    def _on_open_folder(self, sender: Any) -> None:
        try:
            self.home.mkdir(parents=True, exist_ok=True)
            subprocess.Popen(["open", str(self.home)])
        except Exception as exc:
            rumps.alert(title="无法打开配置文件夹", message=str(exc))

    def _on_quit(self, sender: Any) -> None:
        self.quit_app()

    def _on_signal(self, signum: int, frame: Any) -> None:
        self.log.info("收到信号 %s，准备退出", signum)
        self.quit_app()

    def _safe_stop_engine(self) -> None:
        try:
            self.engine.stop()
        except Exception:
            pass

    def quit_app(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        try:
            if getattr(self, "_poll_timer", None) is not None:
                self._poll_timer.stop()
        except Exception:
            pass
        self.log.info("正在退出…")
        try:
            self.engine.stop()
        except Exception:
            self.log.error("停止引擎时出错：\n%s", traceback.format_exc())
        rumps.quit_application()


def main() -> int:
    try:
        app = ClashSpeedSelectorApp()
        app.run()
        app._safe_stop_engine()
        return 0
    except Exception:
        # 启动阶段异常：写入日志并尝试弹窗提示
        try:
            log_file = log_path()
            log_file.parent.mkdir(parents=True, exist_ok=True)
            with open(log_file, "a", encoding="utf-8") as fh:
                fh.write("\n--- 启动失败 ---\n")
                fh.write(traceback.format_exc())
        except Exception:
            pass
        try:
            import rumps as _rumps

            _rumps.alert(title="Clash 优选启动失败", message=traceback.format_exc()[-600:])
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
