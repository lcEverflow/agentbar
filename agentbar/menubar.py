"""Native macOS status item for AgentBar quota sources."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time

import objc
from AppKit import (
    NSAlert,
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSBezierPath,
    NSColor,
    NSEventModifierFlagCommand,
    NSEventModifierFlagControl,
    NSImage,
    NSImageLeading,
    NSLineCapStyleRound,
    NSURL,
    NSMenu,
    NSMenuItem,
    NSStatusBar,
    NSVariableStatusItemLength,
    NSWorkspace,
)
from Foundation import NSObject, NSTimer
from PyObjCTools import AppHelper

from .browser import open_url_async
from .config import Settings
from .menu_spec import build_menu_spec, build_ring_progress, build_title
from .quota import QuotaMonitor
from .server import ApiServer

log = logging.getLogger("agentbar.menubar")

TITLE_REFRESH_SECONDS = 2.0

# 状态栏双环图标（18pt 模板图）。
RING_SIZE = 18.0
_RINGS = (
    # (radius, line_width, track_alpha, fill_alpha)：外圈短窗口、内圈长窗口
    (7.2, 1.75, 0.22, 1.0),
    (4.35, 1.65, 0.18, 0.78),
)


def _atomic_private_write(path, text: str) -> None:
    """Atomically replace a sensitive debug artifact with mode 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = -1  # ownership transferred to ``stream``
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except Exception:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _ring_icon(outer: float | None, inner: float | None) -> NSImage:
    """Draw the short and long quota windows as a macOS template image."""
    img = NSImage.alloc().initWithSize_((RING_SIZE, RING_SIZE))
    img.lockFocus()
    center = (RING_SIZE / 2.0, RING_SIZE / 2.0)
    for (radius, width, track_alpha, fill_alpha), progress in zip(_RINGS, (outer, inner)):
        NSColor.blackColor().colorWithAlphaComponent_(track_alpha).setStroke()
        track = NSBezierPath.bezierPath()
        track.setLineWidth_(width)
        track.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_(
            center, radius, 0.0, 360.0
        )
        track.stroke()
        if progress is None or progress <= 0:
            continue
        NSColor.blackColor().colorWithAlphaComponent_(fill_alpha).setStroke()
        arc = NSBezierPath.bezierPath()
        arc.setLineWidth_(width)
        arc.setLineCapStyle_(NSLineCapStyleRound)
        arc.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise_(
            center, radius, 90.0, 90.0 - 360.0 * min(1.0, progress), True
        )
        arc.stroke()
    img.unlockFocus()
    img.setTemplate_(True)
    return img


class _Bridge(NSObject):
    """Objective-C 桥：菜单 delegate + action/timer target（只在主线程被调用）。"""

    def initWithOwner_(self, owner):
        self = objc.super(_Bridge, self).init()
        if self is None:
            return None
        self.owner = owner
        return self

    def menuWillOpen_(self, menu):
        self.owner._rebuild_menu()

    def onAction_(self, sender):
        self.owner._dispatch(str(sender.representedObject() or ""))

    def onTimer_(self, timer):
        self.owner._update_title()


class AgentBarApp:
    def __init__(self, monitor: QuotaMonitor, settings: Settings, server: ApiServer, request_stop):
        self.monitor = monitor
        self._request_stop = request_stop
        self.settings = settings
        self.server = server
        self._nsapp = None
        self._bridge = None
        self._item = None
        self._menu = None
        self._timer = None
        self._provider_panel = None  # MyToken / Tokenverse 原生设置窗口（懒加载）
        self._ring_key = None    # 双环图标缓存键（进度没变不重画，避免 2s 一次的无谓刷新）
        self._debug_lock = threading.Lock()
        self._debug_pending: tuple[object, str] | None = None
        self._debug_worker_running = False
        self._closing = threading.Event()
    # ---------- lifecycle ----------

    def run(self) -> None:
        self._nsapp = NSApplication.sharedApplication()
        self._nsapp.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        self._bridge = _Bridge.alloc().initWithOwner_(self)
        self._item = NSStatusBar.systemStatusBar().statusItemWithLength_(
            NSVariableStatusItemLength
        )
        self._menu = NSMenu.alloc().init()
        self._menu.setAutoenablesItems_(False)
        self._menu.setDelegate_(self._bridge)
        self._item.setMenu_(self._menu)
        self._item.button().setImagePosition_(NSImageLeading)
        self._update_title()
        self._rebuild_menu()
        self._timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            TITLE_REFRESH_SECONDS, self._bridge, "onTimer:", None, True
        )
        # Install main menu so text fields in our windows get Cmd+C/V/X/Z/A,
        # and Cmd+W closes the front window.
        self._install_main_menu()
        log.info("menu bar up (AppKit)")
        AppHelper.runEventLoop()

    def stop_from_thread(self) -> None:
        """信号处理线程调用：清理已在外部完成，只负责停掉主事件循环。"""
        AppHelper.callAfter(self._terminate)

    def begin_shutdown(self) -> None:
        """Stop accepting menu actions during shutdown."""
        self._closing.set()

    def close_active_provider_logins(self) -> None:
        """Safe from shutdown threads; no-op until the provider window is opened."""
        panel = self._provider_panel
        if panel is not None:
            panel.close_active_logins()

    def _terminate(self) -> None:
        if self._nsapp is not None:
            self._nsapp.terminate_(None)

    def _install_main_menu(self) -> None:
        """Install a minimal main menu so Cmd+C/V/X/Z work in our NSTextView/NSTextField,
        Cmd/Ctrl+W closes the front window, and Cmd/Ctrl+Q quits with full cleanup.

        快捷键只在本 App 处于激活态（面板/对话窗口在前台）时生效——accessory
        进程收不到其他 App 前台时的按键，这是 macOS 的路由规则。
        """
        main = NSMenu.alloc().init()

        app_menu = NSMenu.alloc().initWithTitle_("AgentBar")
        for mask in (NSEventModifierFlagCommand, NSEventModifierFlagControl):
            quit_it = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "Quit AgentBar", "onAction:", "q")
            quit_it.setKeyEquivalentModifierMask_(mask)
            quit_it.setTarget_(self._bridge)
            quit_it.setRepresentedObject_("quit")
            app_menu.addItem_(quit_it)
        app_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("AgentBar", None, "")
        app_item.setSubmenu_(app_menu)
        main.addItem_(app_item)

        edit_menu = NSMenu.alloc().initWithTitle_("Edit")
        for title, sel, key in [
            ("Undo", "undo:", "z"),
            ("Redo", "redo:", "Z"),
            (None, None, None),
            ("Cut", "cut:", "x"),
            ("Copy", "copy:", "c"),
            ("Paste", "paste:", "v"),
            ("Select All", "selectAll:", "a"),
        ]:
            if title is None:
                edit_menu.addItem_(NSMenuItem.separatorItem())
            else:
                it = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, sel, key)
                edit_menu.addItem_(it)
        edit_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Edit", None, "")
        edit_item.setSubmenu_(edit_menu)
        main.addItem_(edit_item)

        win_menu = NSMenu.alloc().initWithTitle_("Window")
        for mask in (NSEventModifierFlagCommand, NSEventModifierFlagControl):
            close_it = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "Close Window", "performClose:", "w")
            close_it.setKeyEquivalentModifierMask_(mask)
            win_menu.addItem_(close_it)
        win_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Window", None, "")
        win_item.setSubmenu_(win_menu)
        main.addItem_(win_item)

        self._nsapp.setMainMenu_(main)

    # ---------- rendering (main thread only) ----------

    def _snapshot(self) -> dict | None:
        try:
            return self.monitor.snapshot()
        except Exception:
            log.exception("snapshot failed")
            return None

    def _update_title(self) -> None:
        if self._item is None:  # run() 之前（含单测）不触碰 AppKit
            return
        snap = self._snapshot()
        if snap is None:
            return
        self._item.button().setTitle_(build_title(snap))
        outer, inner = build_ring_progress(snap)
        key = (
            None if outer is None else round(outer, 2),
            None if inner is None else round(inner, 2),
        )
        if key != self._ring_key:
            self._ring_key = key
            self._item.button().setImage_(_ring_icon(outer, inner))

    def _rebuild_menu(self) -> None:
        if self._menu is None:
            return
        snap = self._snapshot()
        if snap is None:
            return
        self._render(self._menu, build_menu_spec(snap))
        self._write_debug_dump()

    def _render(self, menu, nodes: list[dict]) -> None:
        menu.removeAllItems()
        for node in nodes:
            if node["kind"] == "sep":
                menu.addItem_(NSMenuItem.separatorItem())
                continue
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                node["title"], None, ""
            )
            if node.get("children") is not None:
                sub = NSMenu.alloc().init()
                sub.setAutoenablesItems_(False)
                self._render(sub, node["children"])
                item.setSubmenu_(sub)
            elif node.get("action"):
                item.setTarget_(self._bridge)
                item.setAction_("onAction:")
                item.setRepresentedObject_(node["action"])
            item.setEnabled_(bool(node.get("enabled", True)))
            menu.addItem_(item)

    # ---------- actions（必须毫秒级返回，禁止任何阻塞） ----------

    def _dispatch(self, action: str) -> None:
        if self._closing.is_set() or self.server.stopping:
            return
        try:
            if action == "open_panel":
                self._show_panel()
            elif action == "manage_accounts":
                self._show_panel(manage_accounts=True)
            elif action == "provider_settings":
                self._show_provider_settings()
            elif action == "refresh_all":
                self.monitor.refresh_now()
            elif action.startswith("refresh_quota:"):
                self.monitor.refresh_now(action.removeprefix("refresh_quota:"))
            elif action == "quit":
                self.begin_shutdown()
                self._request_stop()
        except Exception:
            log.exception("menu action failed")

    def _show_panel(self, manage_accounts: bool = False) -> None:
        link = self.server.url(with_token=True, settings="1" if manage_accounts else None)
        if not NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_(link)):
            def report_failure(_link, code, _detail):
                if code:
                    AppHelper.callAfter(self._alert, "无法打开额度面板", "请检查默认浏览器设置。")

            open_url_async(link, report_failure)

    def _show_provider_settings(self) -> None:
        """原生内部额度设置：菜单里始终可发现，不再藏在 Web 面板。"""
        if self._provider_panel is None:
            from .provider_window import ProviderSettingsWindowController

            self._provider_panel = (
                ProviderSettingsWindowController.alloc().initWithMonitor_settings_(
                    self.monitor, self.settings
                )
            )
        self._provider_panel.show_(None)

    def _alert(self, title: str, text: str) -> None:
        self._nsapp.activateIgnoringOtherApps_(True)
        alert = NSAlert.alloc().init()
        alert.setMessageText_(title)
        alert.setInformativeText_(text)
        alert.runModal()

    # ---------- evidence ----------

    def _write_debug_dump(self) -> None:
        try:
            payload = {"ts": time.time(), "title": str(self._item.button().title()),
                       "items": self._dump(self._menu)}
            path = self.settings.state_dir / "menu-debug.json"
            text = json.dumps(payload, ensure_ascii=False, indent=1)
        except Exception:
            log.debug("menu debug dump failed", exc_info=True)
            return
        with self._debug_lock:
            # Menu open is a UI path. Coalesce rapid rebuilds and keep fsync off
            # the AppKit thread; the newest snapshot always drains last.
            self._debug_pending = (path, text)
            if self._debug_worker_running:
                return
            self._debug_worker_running = True
        threading.Thread(
            target=self._drain_debug_dump,
            name="agentbar-menu-debug",
            daemon=True,
        ).start()

    def _drain_debug_dump(self) -> None:
        while True:
            with self._debug_lock:
                job = self._debug_pending
                self._debug_pending = None
                if job is None:
                    self._debug_worker_running = False
                    return
            path, text = job
            try:
                _atomic_private_write(path, text)
            except Exception:
                log.debug("menu debug dump failed", exc_info=True)

    def _dump(self, menu) -> list[dict]:
        out = []
        for i in range(menu.numberOfItems()):
            it = menu.itemAtIndex_(i)
            if it.isSeparatorItem():
                out.append({"sep": True})
                continue
            row = {
                "title": str(it.title()),
                "enabled": bool(it.isEnabled()),
                "action": str(it.representedObject() or ""),
            }
            if it.submenu() is not None:
                row["children"] = self._dump(it.submenu())
            out.append(row)
        return out
