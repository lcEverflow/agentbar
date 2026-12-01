"""Isolated Codex CLI homes and login commands for additional accounts."""

from __future__ import annotations

import os
import shlex
from pathlib import Path

from .config import CODEX_ACCOUNT_ID, Settings

# Account selection must come from the selected home, including when AgentBar
# is started inside a terminal that exports credentials or a custom endpoint.
CODEX_AUTH_ENV = (
    "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN",
    "OPENAI_BASE_URL", "CODEX_CHATGPT_BASE_URL",
)
CODEX_STORAGE_ARGS = ("--config", 'cli_auth_credentials_store="file"')


def codex_account_home(settings: Settings, account_id: str) -> Path:
    if not CODEX_ACCOUNT_ID.fullmatch(account_id):
        raise ValueError("无效的 Codex 账号配置 ID")
    return settings.state_dir.resolve() / "codex-accounts" / account_id


def ensure_codex_home(home: Path) -> None:
    for directory in (home.parent, home):
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or not directory.is_dir():
            raise OSError("Codex 账号目录不可用")
        directory.chmod(0o700)


def codex_account_env(env: dict, home: Path) -> dict:
    return {
        **{key: value for key, value in env.items() if key not in CODEX_AUTH_ENV},
        "CODEX_HOME": str(home),
    }


def codex_login_command(settings: Settings, account_id: str) -> str:
    home = codex_account_home(settings, account_id)
    binary = (settings.tool_paths.get("codex") or "").strip()
    executable = os.path.abspath(os.path.expanduser(binary)) if binary else "codex"
    return shlex.join([
        "env", *(flag for key in CODEX_AUTH_ENV for flag in ("-u", key)),
        f"CODEX_HOME={home}", executable, *CODEX_STORAGE_ARGS, "login",
    ])
