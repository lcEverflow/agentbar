"""Quota menu contents and status item progress."""

from __future__ import annotations

import time

from .quota import USAGE_STALE_SECONDS


def _focus_source(snapshot: dict) -> dict:
    quota = snapshot.get("quota") or {}
    selected = quota.get(snapshot.get("title_provider"))
    if selected is not None:
        return selected
    return next(
        (status for status in quota.values() if status.get("windows") and not status.get("stale")),
        {},
    )


def _fresh_windows(status: dict) -> list[dict]:
    fetched = status.get("fetched_at")
    if fetched and not status.get("stale") and time.time() - fetched < USAGE_STALE_SECONDS:
        return status.get("windows") or []
    return []


def build_title(snapshot: dict) -> str:
    windows = _fresh_windows(_focus_source(snapshot))
    return f"{windows[0]['used_percent']:.0f}%" if windows else ""


def build_ring_progress(snapshot: dict) -> tuple[float | None, float | None]:
    status = _focus_source(snapshot)
    windows = _fresh_windows(status)
    if not windows:
        return None, None
    # Prefer the account's two windows when a limitId also contributes windows.
    group = windows[0].get("model")
    windows = [window for window in windows if window.get("model") == group]
    outer = min(1.0, max(0.0, windows[0]["used_percent"] / 100))
    inner = min(1.0, max(0.0, windows[1]["used_percent"] / 100)) if len(windows) > 1 else None
    return outer, inner


def _action(title: str, action: str, enabled: bool = True) -> dict:
    return {"kind": "action", "title": title, "action": action, "enabled": enabled}


def _info(title: str) -> dict:
    return {"kind": "info", "title": title, "enabled": False}


def _human(value: float) -> str:
    for suffix, scale in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(value) >= scale:
            return f"{value / scale:.1f}{suffix}"
    return f"{value:.0f}"


def _window_value(window: dict) -> str:
    used, total = window.get("used"), window.get("total")
    if window.get("unit") == "credits" and used is not None:
        return f"{_human(used)}/{_human(total)} credits" if total else f"{_human(used)} credits"
    if window.get("unit") == "token" and used is not None:
        return f"{_human(used)} tok"
    return f"{window['used_percent']:.0f}%"


def _quota_submenu(source: str, status: dict) -> dict:
    name = status.get("label") or source
    windows = status.get("windows") or []
    if windows:
        summary = " · ".join(f"{window['label']} {_window_value(window)}" for window in windows[:2])
        if status.get("stale"):
            summary += "（已过期）"
    else:
        summary = "刷新中" if status.get("refreshing") else "暂无额度"

    children = []
    for window in windows:
        line = f"{window['label']} 已用 {_window_value(window)}"
        if window.get("resets_at"):
            reset = time.strftime("%m-%d %H:%M", time.localtime(window["resets_at"]))
            line += f" · {reset} 重置"
        children.append(_info(line))
    if status.get("plan"):
        children.append(_info(f"套餐 {status['plan']}"))
    if status.get("error") or not windows:
        children.append(_info(status.get("detail") or summary))
    if status.get("fetched_at"):
        checked = time.strftime("%m-%d %H:%M", time.localtime(status["fetched_at"]))
        children.append(_info(f"查询于 {checked}"))
    children.append(_action("刷新此来源", f"refresh_quota:{source}", not status.get("refreshing")))
    if source.startswith("codex:"):
        children.append(_action("管理 Codex 账号", "manage_accounts"))
    return {"kind": "submenu", "title": f"{name} — {summary}", "children": children}


def build_menu_spec(snapshot: dict) -> list[dict]:
    quota = snapshot.get("quota") or {}
    nodes = [_quota_submenu(source, status) for source, status in quota.items()]
    if not nodes:
        nodes.append(_info("尚未启用额度来源"))
    return [
        *nodes,
        {"kind": "sep"},
        _action("打开额度面板", "open_panel"),
        _action("管理 Codex 账号", "manage_accounts"),
        _action("刷新全部额度", "refresh_all", bool(quota)),
        _action("额度来源设置", "provider_settings"),
        {"kind": "sep"},
        _action("退出 AgentBar", "quit"),
    ]
