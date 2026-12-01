"""Find installed provider CLIs in both terminal and launchd environments."""

from __future__ import annotations

import os
import shutil
import subprocess


def tool_runtime(tool: str, settings=None) -> tuple[str, dict]:
    configured = (settings.tool_paths.get(tool) or "").strip() if settings else ""
    binary = shutil.which(os.path.expanduser(configured)) if configured else shutil.which(tool)
    if not binary and not configured:
        # launchd may omit Homebrew or nvm; interactive zsh also loads .zshrc.
        for flags in ("-lc", "-lic"):
            try:
                result = subprocess.run(
                    ["/bin/zsh", flags, 'command -v -- "$1"', "agentbar", tool],
                    capture_output=True, text=True, timeout=3, stdin=subprocess.DEVNULL,
                )
                lines = result.stdout.strip().splitlines()
                if result.returncode == 0 and lines and os.path.isabs(lines[-1]):
                    binary = shutil.which(lines[-1])
            except (OSError, subprocess.SubprocessError, UnicodeError):
                continue
            if binary:
                break
    env = dict(os.environ)
    if binary:
        binary = os.path.abspath(binary)
        directory = os.path.dirname(binary)
        path = env.get("PATH", "")
        if directory not in path.split(os.pathsep):
            env["PATH"] = os.pathsep.join((directory, path))
    elif configured:
        # Honor an explicitly configured path, even if unavailable.
        binary = os.path.abspath(os.path.expanduser(configured))
    return binary or "", env
