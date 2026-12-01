"""Authenticated quota dashboard and settings API."""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import urlencode, urlparse

from . import __version__
from .browser_cookies import CookieImportError, import_cookie_header
from .codex_accounts import codex_account_home, codex_login_command, ensure_codex_home
from .config import (
    CODEX_ACCOUNT_ID,
    DEFAULT_QUOTA_SOURCES,
    DEFAULT_PROVIDERS,
    PROVIDER_HOSTS,
    PROVIDER_UNITS,
    Settings,
    save_settings,
)
from .quota import QuotaMonitor
from .usage import credential_status

log = logging.getLogger("agentbar.server")

MAX_BODY = 200_000
REQUEST_IO_TIMEOUT_SECONDS = 15
HANDLER_DRAIN_SECONDS = 5
ALLOWED_HOSTS = {"127.0.0.1", "::1", "localhost"}
_PROXY_HEADERS = {
    "forwarded",
    "via",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
    "true-client-ip",
}
_HTML_CSP = (
    "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
    "form-action 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'self'; img-src 'self' data:"
)


class _BodyError(ValueError):
    """A safe client-facing request-body error with an explicit HTTP status."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class _AdmissionClosed(RuntimeError):
    """Raised when a request reaches its commit point during server shutdown."""


class _RequestAdmission:
    """Close mutation admission instantly, then drain accepted handlers boundedly."""

    def __init__(self) -> None:
        self.stopping = threading.Event()
        self._condition = threading.Condition()
        self._active_handlers = 0

    def enter_handler(self) -> bool:
        with self._condition:
            if self.stopping.is_set():
                return False
            self._active_handlers += 1
            return True

    def leave_handler(self) -> None:
        with self._condition:
            self._active_handlers -= 1
            if self._active_handlers == 0:
                self._condition.notify_all()

    def close(self) -> None:
        # Event.set() does not wait for a long-running handler. Every mutation
        # checks this predicate again immediately before touching the monitor or settings.
        self.stopping.set()

    def require_open(self) -> None:
        if self.stopping.is_set():
            raise _AdmissionClosed("HTTP server is stopping")

    def wait_for_handlers(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        with self._condition:
            while self._active_handlers:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(remaining)
            return True


def _host_of(header: str) -> str:
    """Extract host part from a Host header ([::1]:8737 / 10.1.2.3:8737 / localhost)."""
    header = (header or "").strip()
    if not header or any(char.isspace() for char in header):
        return ""
    if header.startswith("["):
        end = header.find("]")
        if end < 0:
            return ""
        suffix = header[end + 1:]
        if suffix and not (suffix.startswith(":") and suffix[1:].isdigit()):
            return ""
        return header[1:end].lower()
    if header.count(":") > 1:  # IPv6 Host 必须使用 [addr]:port
        return ""
    host, sep, port = header.partition(":")
    if sep and not port.isdigit():
        return ""
    return host.lower()


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _cookie_preview(cookie: str) -> str:
    if not cookie:
        return ""
    names = []
    for part in cookie.split(";"):
        raw = part.strip()
        if "=" not in raw:
            continue
        name = raw.split("=", 1)[0].strip()
        # Never echo arbitrary user input. Only cookie-name tokens are safe to
        # expose; a pasted JWT/Bearer without '=' must remain completely masked.
        if re.fullmatch(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,128}", name):
            names.append(name)
    shown = ", ".join(names[:4]) or "已配置"
    return shown + (" ..." if len(names) > 4 else "")


_CREDENTIAL_STATUSES = {
    "available",
    "not_logged_in",
    "authorization_required",
    "expired",
    "invalid_credentials",
    "api_key_unsupported",
    "unavailable",
    "missing",
    "unsupported",
    "timeout",
    "error",
}


def _quota_credential_diagnostic(
    source: str, *, settings: Settings | None = None, refresh: bool = False,
) -> dict:
    """Return a strictly non-secret view of local CLI authentication state."""
    try:
        raw = credential_status(
            source,
            settings=settings,
            allow_interactive=False,
            refresh=refresh,
        )
    except Exception:
        log.exception("%s CLI credential detection failed", source)
        raw = {}
    status = str(raw.get("status") or "unavailable")
    if status not in _CREDENTIAL_STATUSES:
        status = "unavailable"
    detected_source = str(raw.get("source") or "none")
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", detected_source):
        detected_source = "unknown"
    return {
        "credential_available": bool(raw.get("available")) and status == "available",
        "credential_source": detected_source,
        "credential_status": status,
    }


def _credential_action_message(source: str, diagnostic: dict) -> str:
    name = "Claude Code" if source == "claude" else "Codex CLI"
    status = diagnostic.get("credential_status")
    if status == "api_key_unsupported":
        return (
            "Codex CLI 当前是 API key 登录，无法提供 ChatGPT 订阅额度；"
            "请在 Codex CLI 中登录 ChatGPT 账户后重新检测。"
        )
    if status in {"expired", "invalid_credentials"}:
        return f"{name} 登录态已失效；请在对应 CLI 中重新登录后再检测。"
    if status == "timeout":
        return f"{name} 登录态检测超时；请确认 CLI 可正常运行后重试。"
    if status in {"unsupported", "unavailable", "error"}:
        return f"无法检测 {name} 登录态；请确认 CLI 已安装并可正常运行。"
    return f"未检测到 {name} 登录态；请先在对应 CLI 中完成登录，再重新检测。"


def _provider_config_payload(settings: Settings) -> dict:
    with settings._lock:
        saved_providers = json.loads(json.dumps(settings.providers or {}))
        saved_sources = json.loads(json.dumps(settings.quota_sources or {}))
        usage_auto_refresh = bool(settings.usage_auto_refresh)
        title_provider = settings.title_provider
        accounts = [
            {
                "id": key,
                "name": entry["name"],
                "model": entry["model"],
                "enabled": entry["enabled"],
                "login_command": codex_login_command(settings, key),
            }
            for key, entry in settings.codex_accounts.items()
        ]
    providers = {}
    for name, defaults in DEFAULT_PROVIDERS.items():
        cfg = saved_providers.get(name) or {}
        cookie = str(cfg.get("cookie") or "")
        providers[name] = {
            "enabled": bool(cfg.get("enabled")),
            "unit": cfg.get("unit") if cfg.get("unit") in PROVIDER_UNITS else defaults["unit"],
            "refresh_seconds": int(cfg.get("refresh_seconds") or defaults["refresh_seconds"]),
            "cookie_set": bool(cookie.strip()),
            "cookie_preview": _cookie_preview(cookie),
            "host": PROVIDER_HOSTS.get(name, ""),
        }
    return {
        "ok": True,
        "providers": providers,
        "quota_sources": {
            name: {
                "enabled": bool((saved_sources.get(name) or {}).get("enabled")),
                **(
                    {"model": str((saved_sources.get(name) or {}).get("model") or "")}
                    if name == "codex" else {}
                ),
            }
            for name in DEFAULT_QUOTA_SOURCES
        },
        "usage_auto_refresh": usage_auto_refresh,
        "title_provider": title_provider,
        "codex_accounts": accounts,
    }


def _apply_provider_settings(
    settings: Settings,
    payload: dict,
    before_commit=None,
) -> None:
    if not isinstance(payload, dict):
        raise ValueError("配置请求必须是 JSON object")
    unknown_top_level = set(payload) - {
        "providers", "quota_sources", "usage_auto_refresh", "title_provider",
    }
    if unknown_top_level:
        raise ValueError(f"未知配置字段: {sorted(unknown_top_level)[0]!r}")
    source_payload = payload.get("quota_sources", {})
    if not isinstance(source_payload, dict):
        raise ValueError("quota_sources 必须是 JSON object")
    unknown_sources = set(source_payload) - set(DEFAULT_QUOTA_SOURCES)
    if unknown_sources:
        raise ValueError(f"未知 quota source: {sorted(unknown_sources)[0]!r}")
    for name, incoming in source_payload.items():
        if not isinstance(incoming, dict):
            raise ValueError(f"quota_sources.{name} 必须是 JSON object")
        allowed = {"enabled"} if name == "claude" else {"enabled", "model"}
        rejected = set(incoming) - allowed
        if rejected:
            field = sorted(rejected)[0]
            raise ValueError(
                f"quota_sources.{name}.{field} 不再接受；"
                f"{name} 凭据由本机 CLI 自动检测，API 不接收任何密钥或账号字段"
            )
    with settings._lock:
        providers = payload.get("providers", {})
        if not isinstance(providers, dict):
            raise ValueError("providers 必须是 JSON object")
        merged = json.loads(json.dumps(settings.providers or DEFAULT_PROVIDERS))
        for name, defaults in DEFAULT_PROVIDERS.items():
            incoming = providers.get(name)
            if incoming is None:
                continue
            if not isinstance(incoming, dict):
                raise ValueError(f"providers.{name} 必须是 JSON object")
            cfg = merged.setdefault(name, dict(defaults))
            if "enabled" in incoming:
                cfg["enabled"] = _clean_bool_field(
                    incoming.get("enabled"), f"providers.{name}.enabled",
                )
            if "unit" in incoming:
                unit = incoming.get("unit")
                if not isinstance(unit, str) or unit not in PROVIDER_UNITS:
                    raise ValueError(
                        f"providers.{name}.unit 必须是 "
                        f"{', '.join(PROVIDER_UNITS)} 之一"
                    )
                cfg["unit"] = unit
            if "refresh_seconds" in incoming:
                seconds = incoming.get("refresh_seconds")
                if isinstance(seconds, bool) or not isinstance(seconds, int):
                    raise ValueError(
                        f"providers.{name}.refresh_seconds 必须是整数"
                    )
                cfg["refresh_seconds"] = min(86_400, max(60, seconds))
            if "cookie" in incoming:
                # Missing cookie keeps the existing secret; explicit empty string clears it.
                cfg["cookie"] = _clean_credential_field(
                    incoming.get("cookie"), "Cookie", 65_536,
                )

        next_title = settings.title_provider
        if "title_provider" in payload:
            title = payload.get("title_provider")
            if not isinstance(title, str) or title not in {
                *DEFAULT_QUOTA_SOURCES, *DEFAULT_PROVIDERS,
                *(f"codex:{key}" for key in settings.codex_accounts),
            }:
                raise ValueError("title_provider 无效")
            next_title = title
        sources = json.loads(json.dumps(settings.quota_sources or DEFAULT_QUOTA_SOURCES))
        for cfg in sources.values():
            if isinstance(cfg, dict):
                for legacy_secret in ("access_token", "api_key", "account_id"):
                    cfg.pop(legacy_secret, None)
        for name, defaults in DEFAULT_QUOTA_SOURCES.items():
            incoming = source_payload.get(name)
            if incoming is None:
                continue
            if not isinstance(incoming, dict):
                raise ValueError(f"quota_sources.{name} 必须是 JSON object")
            cfg = sources.setdefault(name, dict(defaults))
            if "enabled" in incoming:
                cfg["enabled"] = _clean_bool_field(
                    incoming.get("enabled"), f"quota_sources.{name}.enabled",
                )
            if name == "codex" and "model" in incoming:
                cfg["model"] = _clean_credential_field(
                    incoming.get("model"), "Codex limitId", 160,
                )
            if name == "claude":
                cfg.pop("model", None)
        next_auto_refresh = settings.usage_auto_refresh
        if "usage_auto_refresh" in payload:
            next_auto_refresh = _clean_bool_field(
                payload.get("usage_auto_refresh"), "usage_auto_refresh",
            )

        # 保存失败时恢复旧内存状态，避免 API 回报失败却部分生效。
        old = (
            settings.title_provider,
            settings.providers,
            settings.quota_sources,
            settings.usage_auto_refresh,
        )
        if before_commit is not None:
            before_commit()
        settings.title_provider = next_title
        settings.providers = merged
        settings.quota_sources = sources
        settings.usage_auto_refresh = next_auto_refresh
        try:
            save_settings(settings)
        except Exception:
            (
                settings.title_provider,
                settings.providers,
                settings.quota_sources,
                settings.usage_auto_refresh,
            ) = old
            raise


def _apply_codex_account(settings: Settings, payload: dict) -> None:
    action = payload.get("action")
    key = payload.get("id")
    if action not in ("add", "update", "remove"):
        raise ValueError("无效的 Codex 账号操作")
    if action != "add" and (
        not isinstance(key, str) or not CODEX_ACCOUNT_ID.fullmatch(key)
    ):
        raise ValueError("无效的 Codex 账号配置 ID")
    allowed = {"action"} if action == "add" else {"action", "id"}
    if action != "remove":
        allowed.update({"name", "model", "enabled"})
    if set(payload) - allowed:
        raise ValueError("账号配置只接受名称、启用状态和 limitId")

    with settings._lock:
        old_accounts = settings.codex_accounts
        old_title = settings.title_provider
        accounts = dict(old_accounts)
        title = old_title
        if action != "add" and key not in accounts:
            raise ValueError("此 Codex 账号已移除，请重新加载面板")
        if action == "remove":
            accounts.pop(key)
            if title == f"codex:{key}":
                title = "codex"
        else:
            previous = accounts.get(key, {"name": "", "model": "", "enabled": True})
            name = _clean_credential_field(payload.get("name", previous["name"]), "账号名称", 64)
            if not name or any(ord(char) < 32 or ord(char) == 127 for char in name):
                raise ValueError("请输入有效的账号名称")
            if name == "默认账号" or any(
                entry["name"].casefold() == name.casefold()
                for account_id, entry in accounts.items()
                if account_id != key
            ):
                raise ValueError("该 Codex 账号名称已被使用")
            model = _clean_credential_field(payload.get("model", previous["model"]), "limitId", 160)
            enabled = _clean_bool_field(payload.get("enabled", previous["enabled"]), "启用账号")
            if action == "add":
                key = secrets.token_hex(8)
                home = codex_account_home(settings, key)
                while key in accounts or home.exists():
                    key = secrets.token_hex(8)
                    home = codex_account_home(settings, key)
                ensure_codex_home(home)
            accounts[key] = {"name": name, "model": model, "enabled": enabled}
        settings.codex_accounts = accounts
        settings.title_provider = title
        try:
            save_settings(settings)
        except Exception:
            settings.codex_accounts = old_accounts
            settings.title_provider = old_title
            if action == "add":
                try:
                    home.rmdir()
                except OSError:
                    pass
            raise


def _clean_credential_field(value, label: str, max_len: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label}必须是字符串")
    value = value.strip()
    if len(value) > max_len:
        raise ValueError(f"{label} 过长")
    if any(char in value for char in "\r\n\x00"):
        raise ValueError(f"{label} 不能包含换行或 NUL")
    return value


def _clean_bool_field(value, label: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{label} 必须是 boolean")
    return value


class ApiServer:
    def __init__(self, monitor: QuotaMonitor, settings: Settings):
        self.settings = settings
        self.monitor = monitor
        self._admission = _RequestAdmission()
        handler = _make_handler(monitor, settings, self._admission)
        bind = "0.0.0.0" if settings.lan_access else "127.0.0.1"
        self.httpd = ThreadingHTTPServer((bind, settings.port), handler)
        # We provide our own bounded drain. ThreadingMixIn's default unbounded
        # join can hang SIGTERM behind a slow Keychain/browser-cookie import.
        # Lingering daemon handlers cannot commit after admission closes.
        self.httpd.daemon_threads = True
        self.httpd.block_on_close = False
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()
        self._started = False
        self._stopped = False

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    @property
    def stopping(self) -> bool:
        return self._admission.stopping.is_set()

    def url(self, with_token: bool = False, **query: str) -> str:
        """Return a local dashboard link; its token stays in the URL fragment."""
        base = f"http://127.0.0.1:{self.port}/"
        params = {key: str(value) for key, value in query.items() if value is not None}
        query_string = f"?{urlencode(params)}" if params else ""
        # Fragment 不会进入 HTTP request line / proxy log / Referer。
        fragment = f"#{urlencode({'token': self.settings.token})}" if with_token else ""
        return base + query_string + fragment

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._started or self._stopped:
                return
            self._thread = threading.Thread(
                target=self.httpd.serve_forever, name="agentbar-http", daemon=True
            )
            self._thread.start()
            self._started = True
        log.info("api server on %s", self.url())

    def stop(self) -> None:
        # Hold the lifecycle lock through the drain so concurrent stop callers do
        # not return before the owner has finished waiting for accepted handlers.
        with self._lifecycle_lock:
            if self._stopped:
                return
            self._stopped = True
            # Linearization point: long-running accepted requests may finish
            # their read/import work, but every commit path rejects afterwards.
            self._admission.close()
            thread = self._thread
            if self._started:
                self.httpd.shutdown()
            # server_close is sufficient before start (shutdown would deadlock).
            self.httpd.server_close()
            if thread and thread is not threading.current_thread():
                thread.join(timeout=5)
                if thread.is_alive():
                    log.warning("HTTP server thread did not stop within 5s")
            if not self._admission.wait_for_handlers(HANDLER_DRAIN_SECONDS):
                log.warning(
                    "HTTP handlers did not drain within %ss; late mutations remain rejected",
                    HANDLER_DRAIN_SECONDS,
                )


def _load_web(name: str) -> str:
    return resources.files("agentbar").joinpath(f"web/{name}").read_text("utf-8")


def _make_handler(monitor: QuotaMonitor, settings: Settings, admission: _RequestAdmission):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"AgentBar/{__version__}"
        sys_version = ""

        # ---------- plumbing ----------

        def setup(self) -> None:
            self._admission_entered = False
            super().setup()
            self._admission_entered = admission.enter_handler()
            # Bound slow header/body clients too. In-process work is governed by
            # the admission predicate and our separate bounded handler drain.
            self.connection.settimeout(REQUEST_IO_TIMEOUT_SECONDS)

        def finish(self) -> None:
            try:
                super().finish()
            finally:
                if self._admission_entered:
                    self._admission_entered = False
                    admission.leave_handler()

        def _reject_if_stopping(self) -> bool:
            if not self._admission_entered or admission.stopping.is_set():
                try:
                    self._json(503, {
                        "ok": False,
                        "error": "AgentBar 正在退出，拒绝新的操作",
                    })
                except OSError:
                    pass
                return True
            return False

        def log_message(self, fmt, *args):  # 安静，不刷 stderr
            log.debug("http: " + fmt, *args)

        def _json(self, code: int, obj: dict) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._security_headers()
            self.end_headers()
            self.wfile.write(body)

        def _html(self, text: str) -> None:
            body = text.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", _HTML_CSP)
            self._security_headers()
            self.end_headers()
            self.wfile.write(body)

        def _security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            self.send_header("Cross-Origin-Opener-Policy", "same-origin")

        def _host_ok(self) -> bool:
            host = _host_of(self.headers.get("Host"))
            if host in ALLOWED_HOSTS:
                return True
            # LAN 模式放行 IP 字面量（手机浏览器以 http://10.x.x.x:8737 访问）。
            # 其余域名一律拒绝：DNS rebinding 攻击必须经由域名；
            return settings.lan_access and _is_ip_literal(host)

        def _authed(self) -> bool:
            # Query token 会泄漏到访问日志/历史/Referer，只接受请求头。
            token = self.headers.get("X-Agentbar-Token") or ""
            return bool(token) and hmac.compare_digest(token.encode(), settings.token.encode())

        def _body(self) -> dict:
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                raise _BodyError(400, "Content-Length 无效")
            if n < 0:
                raise _BodyError(400, "Content-Length 无效")
            if n == 0:
                return {}
            if n > MAX_BODY:
                # Consume one bounded body window before answering. Returning
                # immediately can close the socket while a normal client is
                # still sending a just-over-limit payload, turning the useful
                # 413 into a platform-dependent connection reset. Never drain
                # an attacker-declared unbounded length; socket timeout still
                # caps slow senders.
                try:
                    self.rfile.read(min(n, MAX_BODY + 1))
                except OSError:
                    pass
                raise _BodyError(413, f"请求体过大（上限 {MAX_BODY} 字节）")
            try:
                value = json.loads(self.rfile.read(n).decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError, OSError):
                raise _BodyError(400, "请求体必须是合法 JSON object")
            if not isinstance(value, dict):
                raise _BodyError(400, "请求体必须是 JSON object")
            return value

        def _persistence_unavailable(self, operation: str) -> None:
            # Never echo exception details: filesystem paths or secret-bearing
            # payload fragments may be present in lower-layer errors.
            log.exception("%s persistence failed", operation)
            self._json(503, {
                "ok": False,
                "error": "本地状态保存失败，操作未生效；请检查磁盘后重试",
            })

        def _trusted_local(self) -> bool:
            """Only a direct local request may touch credentials or account settings.

            Cloudflared and other reverse proxies connect from 127.0.0.1 too, so
            peer IP alone is not a trust boundary. Require a loopback Host and
            reject all common proxy provenance headers as well.
            """
            try:
                peer_loopback = ipaddress.ip_address(self.client_address[0]).is_loopback
            except (ValueError, IndexError, TypeError):
                return False
            if not peer_loopback or _host_of(self.headers.get("Host")) not in ALLOWED_HOSTS:
                return False
            for name in self.headers.keys():
                lowered = name.lower()
                if (
                    lowered in _PROXY_HEADERS
                    or lowered.startswith("cf-")
                    or lowered.startswith("x-forwarded-")
                ):
                    return False
            return True

        # ---------- routing ----------

        def do_GET(self):
            if self._reject_if_stopping():
                return
            if not self._host_ok():
                self._json(403, {"ok": False, "error": "bad host"})
                return
            path = urlparse(self.path).path.rstrip("/") or "/"

            if path in {"/", "/m"}:
                self._html(_INDEX_HTML)
                return
            if path == "/api/ping":
                self._json(200, {"ok": True, "app": "agentbar", "version": __version__})
                return
            if not self._authed():
                self._json(401, {"ok": False, "error": "unauthorized"})
                return
            if path == "/api/state":
                self._json(200, {"ok": True, **monitor.snapshot()})
                return
            if path == "/api/provider-config":
                if not self._trusted_local():
                    self._json(403, {
                        "ok": False,
                        "error": "额度与凭据配置只能在本机 AgentBar 面板中查看",
                    })
                    return
                self._json(200, _provider_config_payload(settings))
                return
            self._json(404, {"ok": False, "error": "not found"})

        def do_POST(self):
            if self._reject_if_stopping():
                return
            if not self._host_ok():
                self._json(403, {"ok": False, "error": "bad host"})
                return
            path = urlparse(self.path).path.rstrip("/")
            if not self._authed():
                self._json(401, {"ok": False, "error": "unauthorized"})
                return
            local_only = {
                "/api/provider-config",
                "/api/provider-config/detect-credential",
                "/api/provider-config/import-cookie",
                "/api/codex-accounts",
            }
            if path not in local_only and path != "/api/quota/refresh":
                self._json(404, {"ok": False, "error": "not found"})
                return
            if path in local_only and not self._trusted_local():
                self._json(403, {"ok": False, "error": "该操作仅允许本机直连"})
                return
            try:
                body = self._body()
            except _BodyError as e:
                self._json(e.status, {"ok": False, "error": str(e)})
                return

            if path == "/api/quota/refresh":
                tool = body.get("tool")
                if set(body) - {"tool"} or (
                    tool is not None and (
                        not isinstance(tool, str) or tool not in monitor.provider_tools()
                    )
                ):
                    self._json(400, {"ok": False, "error": "请选择已启用的额度来源"})
                    return
                if not self._reject_if_stopping():
                    monitor.refresh_now(tool)
                    self._json(202, {"ok": True, "message": "已请求刷新额度"})
                return

            if path == "/api/codex-accounts":
                try:
                    with settings._lock:
                        admission.require_open()
                        _apply_codex_account(settings, body)
                        monitor.reload_fetchers()
                except _AdmissionClosed:
                    self._reject_if_stopping()
                    return
                except ValueError as e:
                    self._json(400, {"ok": False, "error": str(e)})
                    return
                except OSError:
                    self._persistence_unavailable("Codex account")
                    return
                self._json(200, _provider_config_payload(settings))
                return
            if path == "/api/provider-config":
                if not self._trusted_local():
                    self._json(403, {
                        "ok": False,
                        "error": "额度与凭据配置只能在本机 AgentBar 面板中保存",
                    })
                    return
                try:
                    with settings._lock:
                        _apply_provider_settings(
                            settings, body, before_commit=admission.require_open,
                        )
                        monitor.reload_fetchers()
                except _AdmissionClosed:
                    self._reject_if_stopping()
                    return
                except ValueError as e:
                    self._json(400, {"ok": False, "error": str(e)})
                    return
                except OSError:
                    self._persistence_unavailable("provider config")
                    return
                except Exception:
                    log.exception("provider config save failed")
                    self._json(500, {"ok": False, "error": "配置保存失败"})
                    return
                self._json(200, {
                    **_provider_config_payload(settings),
                    "message": "额度配置已保存；已登录的来源将刷新，未登录来源保持待检测状态",
                })
                return
            if path == "/api/provider-config/detect-credential":
                if not self._trusted_local():
                    self._json(403, {
                        "ok": False,
                        "error": "CLI 登录态检测仅允许本机直连",
                    })
                    return
                if set(body) - {"source"}:
                    self._json(400, {
                        "ok": False,
                        "error": "登录态检测只接受 source 字段，不接受任何凭据",
                    })
                    return
                source = body.get("source")
                if not isinstance(source, str) or source not in DEFAULT_QUOTA_SOURCES:
                    self._json(400, {
                        "ok": False,
                        "error": f"未知 quota source: {source!r}",
                    })
                    return
                diagnostic = _quota_credential_diagnostic(
                    source, settings=settings, refresh=True,
                )
                try:
                    admission.require_open()
                    monitor.reload_fetchers(refresh=False)
                except _AdmissionClosed:
                    self._reject_if_stopping()
                    return
                with settings._lock:
                    enabled = bool(
                        ((settings.quota_sources or {}).get(source) or {}).get(
                            "enabled"
                        )
                    )
                refreshed = False
                if diagnostic["credential_available"] and enabled:
                    monitor.refresh_now(source)
                    refreshed = True
                message = (
                    f"{source} CLI 登录态已重新检测"
                    + ("，额度刷新已触发" if refreshed else "")
                    if diagnostic["credential_available"]
                    else _credential_action_message(source, diagnostic)
                )
                self._json(200, {
                    **_provider_config_payload(settings),
                    "message": message,
                    **diagnostic,
                })
                return
            if path == "/api/provider-config/import-cookie":
                if not self._trusted_local():
                    self._json(403, {"ok": False, "error": "Cookie 导入仅允许本机直连"})
                    return
                provider = str(body.get("provider") or "")
                host = PROVIDER_HOSTS.get(provider)
                if not host:
                    self._json(400, {"ok": False, "error": f"未知 provider: {provider!r}"})
                    return
                try:
                    imported = import_cookie_header(host)
                except CookieImportError as e:
                    self._json(400, {"ok": False, "error": str(e)})
                    return
                try:
                    with settings._lock:
                        # Cookie/Keychain scanning is intentionally outside the
                        # settings lock and can outlive bounded server drain.
                        # Re-check at the real commit point so a late result can
                        # never resurrect credentials during/after shutdown.
                        admission.require_open()
                        old_providers = settings.providers
                        providers = json.loads(json.dumps(
                            settings.providers or DEFAULT_PROVIDERS
                        ))
                        cfg = providers.setdefault(
                            provider, dict(DEFAULT_PROVIDERS[provider])
                        )
                        cfg["enabled"] = True
                        cfg["cookie"] = _clean_credential_field(
                            imported.header, "Cookie", 65_536,
                        )
                        settings.providers = providers
                        try:
                            save_settings(settings)
                        except Exception:
                            settings.providers = old_providers
                            raise
                    monitor.reload_fetchers()
                except _AdmissionClosed:
                    self._reject_if_stopping()
                    return
                except ValueError as e:
                    self._json(400, {"ok": False, "error": str(e)})
                    return
                except OSError:
                    self._persistence_unavailable("provider cookie import")
                    return
                except Exception:
                    log.exception("provider cookie import save failed")
                    self._json(500, {"ok": False, "error": "Cookie 保存失败"})
                    return
                self._json(200, {
                    **_provider_config_payload(settings),
                    "message": (
                        f"已从 {imported.source} 导入 {imported.count} 个 Cookie，"
                        f"{provider} 已启用"
                    ),
                })
                return
    _INDEX_HTML = _load_web("index.html")
    return Handler
