"""py2app entry point for the native AgentBar menu bar."""

import sys
from importlib import resources

# The bundle includes source packages. Python must not add or replace cache
# files after the app has been signed.
sys.dont_write_bytecode = True

from agentbar.cli import main  # noqa: E402


def _bundle_smoke() -> None:
    """Exercise the imports and quota dashboard resource inside the frozen app."""
    import AppKit  # noqa: F401
    import Foundation  # noqa: F401
    import websocket  # noqa: F401

    from agentbar import menubar, provider_window  # noqa: F401

    dashboard = resources.files("agentbar").joinpath("web/index.html").read_text("utf-8")
    if "用量与额度" not in dashboard:
        raise RuntimeError("bundled quota dashboard is invalid")
    print("AgentBar bundle smoke test passed")


if __name__ == "__main__":
    args = [arg for arg in sys.argv[1:] if not arg.startswith("-psn")]
    if args == ["--bundle-smoke"]:
        _bundle_smoke()
    else:
        main(args or ["run"])
