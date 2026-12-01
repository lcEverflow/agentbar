"""Native menu behavior and offscreen AppKit rendering."""

import os
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from agentbar.menubar import AgentBarApp, _atomic_private_write, _ring_icon


def _app():
    calls = []
    app = AgentBarApp(
        SimpleNamespace(refresh_now=lambda source=None: calls.append(source)),
        settings=SimpleNamespace(),
        server=SimpleNamespace(stopping=False),
        request_stop=lambda: calls.append("quit"),
    )
    return app, calls


def test_refresh_menu_dispatch_is_account_scoped():
    app, calls = _app()
    app._dispatch("refresh_quota:codex:0123456789abcdef")
    app._dispatch("refresh_all")
    assert calls == ["codex:0123456789abcdef", None]


def test_open_panel_and_settings_menu_actions(monkeypatch):
    app, _ = _app()
    opened = []
    monkeypatch.setattr(app, "_show_panel", lambda: opened.append("dashboard"))
    monkeypatch.setattr(app, "_show_provider_settings", lambda: opened.append("settings"))
    app._dispatch("open_panel")
    app._dispatch("provider_settings")
    assert opened == ["dashboard", "settings"]


def test_quit_closes_menu_admission_and_signals_runtime_once():
    app, calls = _app()
    app._dispatch("quit")
    app._dispatch("refresh_all")
    app._dispatch("quit")
    assert calls == ["quit"]


def test_debug_dump_write_is_atomic_and_private(tmp_path, monkeypatch):
    target = tmp_path / "menu-debug.json"
    target.write_text("old", encoding="utf-8")
    target.chmod(0o644)
    replacements = []
    real_replace = os.replace

    def observe_replace(source, destination):
        source = Path(source)
        replacements.append((source.parent, source.read_text("utf-8"),
                             stat.S_IMODE(source.stat().st_mode)))
        real_replace(source, destination)

    monkeypatch.setattr("agentbar.menubar.os.replace", observe_replace)
    _atomic_private_write(target, '{"quota":"private"}')

    assert replacements == [(tmp_path, '{"quota":"private"}', 0o600)]
    assert target.read_text("utf-8") == '{"quota":"private"}'
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert list(tmp_path.glob(".*.tmp")) == []


def test_menu_debug_fsync_is_off_main_thread_and_rapid_updates_coalesce(
    tmp_path, monkeypatch,
):
    app, _ = _app()
    app.settings.state_dir = tmp_path
    app._item = SimpleNamespace(
        button=lambda: SimpleNamespace(title=lambda: "AgentBar")
    )
    app._menu = object()
    app._dump = lambda _menu: []
    entered = threading.Event()
    release = threading.Event()
    writes = []

    def blocked_write(_path, text):
        entered.set()
        assert release.wait(2)
        writes.append(text)

    monkeypatch.setattr("agentbar.menubar._atomic_private_write", blocked_write)

    start = time.monotonic()
    app._write_debug_dump()
    assert time.monotonic() - start < 0.05
    assert entered.wait(1)
    app._write_debug_dump()
    app._write_debug_dump()
    release.set()
    deadline = time.time() + 2
    while app._debug_worker_running and time.time() < deadline:
        time.sleep(0.01)

    assert len(writes) == 2  # first in flight + one coalesced latest snapshot


def test_main_menu_has_ctrl_and_cmd_shortcuts():
    """⌃W/⌘W 关窗、⌃Q/⌘Q 退出：主菜单里必须各挂两份键位，quit 走 bridge 完整清理。"""
    from AppKit import (
        NSApplication,
        NSEventModifierFlagCommand,
        NSEventModifierFlagControl,
    )
    from agentbar.menubar import _Bridge

    app, _ = _app()
    app._nsapp = NSApplication.sharedApplication()
    app._bridge = _Bridge.alloc().initWithOwner_(app)
    app._install_main_menu()

    main = app._nsapp.mainMenu()
    found = []  # (title, key, mask, representedObject)
    for i in range(main.numberOfItems()):
        sub = main.itemAtIndex_(i).submenu()
        if sub is None:
            continue
        for j in range(sub.numberOfItems()):
            it = sub.itemAtIndex_(j)
            if str(it.keyEquivalent()) in ("w", "q"):
                found.append((str(it.keyEquivalent()),
                              int(it.keyEquivalentModifierMask()),
                              str(it.representedObject() or "")))
    def has(key, mask, rep=""):
        return any(k == key and m & mask and r == rep for k, m, r in found)

    assert has("w", NSEventModifierFlagCommand) and has("w", NSEventModifierFlagControl)
    assert has("q", NSEventModifierFlagCommand, "quit") and has("q", NSEventModifierFlagControl, "quit")


def test_ring_icon_renders_offscreen():
    for outer, inner in ((0.37, 0.8), (None, None), (1.0, 0.0), (1.5, None)):
        image = _ring_icon(outer, inner)
        assert image.isTemplate()
        assert image.size().width == 18.0 and image.size().height == 18.0
