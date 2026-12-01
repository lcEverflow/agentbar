"""Start AgentBar or read the running instance’s quota dashboard."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import stat
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlencode

from . import __version__
from .browser import open_panel_url
from .config import Settings, load_settings
from .quota import QuotaMonitor
from .server import ApiServer
from .store import RuntimeStore


def _setup_logging(settings: Settings) -> None:
    log_path = settings.state_dir / "agentbar.log"
    fd = os.open(
        log_path,
        os.O_WRONLY | os.O_CREAT | os.O_APPEND,
        stat.S_IRUSR | stat.S_IWUSR,
    )
    try:
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
    finally:
        os.close(fd)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(log_path, encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )


# ---------------- client-side helpers ----------------


def _endpoint(settings: Settings) -> tuple[str, str]:
    store = RuntimeStore(settings.state_dir)
    rt = store.read_runtime()
    port = rt["port"] if rt else settings.port
    return f"http://127.0.0.1:{port}", settings.token


def _request(settings: Settings, method: str, path: str, body: dict | None = None) -> dict:
    base, token = _endpoint(settings)
    req = urllib.request.Request(
        base + path,
        method=method,
        headers={"X-Agentbar-Token": token, "Content-Type": "application/json"},
        data=json.dumps(body).encode() if body is not None else None,
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())
        except Exception:
            return {"ok": False, "error": f"HTTP {e.code}"}
    except (urllib.error.URLError, OSError):
        print("无法连接 AgentBar，请先运行 agentbar run", file=sys.stderr)
        sys.exit(2)


def _instance_alive(settings: Settings) -> bool:
    base, _ = _endpoint(settings)
    try:
        with urllib.request.urlopen(base + "/api/ping", timeout=2) as r:
            return json.loads(r.read().decode()).get("app") == "agentbar"
    except Exception:
        return False


# ---------------- subcommands ----------------


def _cleanup_runtime(monitor, server, store, app=None) -> None:
    actions = []
    if app is not None:
        app.begin_shutdown()
    if server is not None:
        actions.append(("HTTP server", server.stop))
    if app is not None:
        actions.append(("provider login", app.close_active_provider_logins))
    actions.extend([
        ("quota monitor", monitor.stop),
        ("runtime file", store.clear_runtime),
    ])
    first_error = None
    for label, action in actions:
        try:
            action()
        except Exception as exc:
            if first_error is None:
                first_error = exc
            logging.getLogger("agentbar.cli").exception("failed to stop %s", label)
    if first_error is not None:
        raise first_error


def cmd_run(args, settings: Settings) -> int:
    if args.port is not None:
        settings.port = args.port
    _setup_logging(settings)
    store = RuntimeStore(settings.state_dir)
    monitor = QuotaMonitor(settings)
    stop_event = threading.Event()
    server = app = None

    def request_stop(*_):
        stop_event.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        server = ApiServer(monitor, settings)
        server.start()
        monitor.start_background()
        store.write_runtime(server.port)
        if stop_event.is_set():
            return 0
        print(f"AgentBar v{__version__} 额度面板 {server.url()}", flush=True)
        if args.headless:
            stop_event.wait()
            return 0

        from .menubar import AgentBarApp

        app = AgentBarApp(monitor, settings, server, request_stop)

        def watch_stop():
            stop_event.wait()
            try:
                _cleanup_runtime(monitor, server, store, app)
            finally:
                app.stop_from_thread()

        threading.Thread(target=watch_stop, name="agentbar-stop", daemon=True).start()
        app.run()
    finally:
        _cleanup_runtime(monitor, server, store, app)
    return 0


def cmd_status(args, settings: Settings) -> int:
    state = _request(settings, "GET", "/api/state")
    if not state.get("ok"):
        print(state.get("error") or "无法读取额度", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(state["quota"], ensure_ascii=False, indent=2))
    elif not state["quota"]:
        print("尚未启用额度来源。运行 agentbar open 配置账号。")
    else:
        for name, status in state["quota"].items():
            label = status.get("label") or name
            print(f"{label}  {status['detail']}")
    return 0


def cmd_refresh(args, settings: Settings) -> int:
    response = _request(settings, "POST", "/api/quota/refresh", {"tool": args.source})
    print(response.get("message") or response.get("error"))
    return 0 if response.get("ok") else 1


def cmd_open(args, settings: Settings) -> int:
    base, token = _endpoint(settings)
    # Fragment 只由浏览器端消费，不会进入 HTTP/proxy 日志。
    # 终端只显示无凭据基础 URL，避免 shell 历史/日志泄漏 token。
    url = f"{base}/#{urlencode({'token': token})}"
    print(f"正在打开 AgentBar 面板：{base}/")
    if _instance_alive(settings):
        if not open_panel_url(url):
            print(
                "无法调用 macOS 浏览器；为避免泄漏访问令牌，"
                "未在终端输出完整链接。请从 AgentBar 菜单栏打开面板。",
                file=sys.stderr,
            )
            return 1
    else:
        print("AgentBar 未运行，请先执行 agentbar run", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="agentbar", description="macOS 菜单栏额度监控")
    parser.add_argument("--state-dir", help="状态目录（默认 ~/.agentbar）")
    parser.add_argument("--version", action="version", version=f"agentbar {__version__}")
    commands = parser.add_subparsers(dest="cmd", required=True)

    run = commands.add_parser("run", help="启动 AgentBar")
    run.add_argument("--headless", action="store_true", help="只启动 Web 额度面板")
    run.add_argument("--port", type=int, help="覆盖面板端口")
    run.set_defaults(fn=cmd_run)
    status = commands.add_parser("status", help="查看各账号额度")
    status.add_argument("--json", action="store_true", help="输出 JSON")
    status.set_defaults(fn=cmd_status)
    refresh = commands.add_parser("refresh", help="刷新额度")
    refresh.add_argument("source", nargs="?", help="额度来源 ID，省略时刷新全部")
    refresh.set_defaults(fn=cmd_refresh)
    commands.add_parser("open", help="打开本机额度面板").set_defaults(fn=cmd_open)

    args = parser.parse_args(argv)
    state_dir = Path(args.state_dir) if args.state_dir else None
    settings = load_settings(state_dir, migrate=False)
    if args.cmd == "run":
        if args.port is not None:
            if not 0 <= args.port <= 65_535:
                parser.error("--port 必须介于 0 与 65535 之间")
            settings.port = args.port
        if _instance_alive(settings):
            print("AgentBar 已在运行。运行 agentbar open 打开面板。", file=sys.stderr)
            sys.exit(2)
        settings = load_settings(state_dir)
    sys.exit(args.fn(args, settings))
