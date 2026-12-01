"""Private, atomic discovery record for the running AgentBar instance."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path


class RuntimeStore:
    def __init__(self, state_dir: Path):
        self.runtime_path = Path(state_dir) / "runtime.json"
        self._lock = threading.RLock()

    @staticmethod
    def _write_private_json(path: Path, payload: dict) -> None:
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        try:
            os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd = -1
                json.dump(payload, handle, ensure_ascii=False, indent=1)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
            # mkstemp + fchmod already made the committed inode private. Keep
            # this repair best-effort so a post-commit metadata error cannot be
            # reported as an uncommitted write to transactional callers.
            try:
                os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass
            tmp = ""
        finally:
            if fd >= 0:
                os.close(fd)
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def write_runtime(self, port: int) -> None:
        with self._lock:
            with self._runtime_file_lock():
                self._write_private_json(self.runtime_path, {
                    "port": port,
                    "pid": os.getpid(),
                    "started_at": time.time(),
                })

    def read_runtime(self) -> dict | None:
        with self._lock:
            if not self.runtime_path.exists():
                return None
            try:
                data = json.loads(self.runtime_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                return None
            if not isinstance(data, dict):
                return None
            port = data.get("port")
            if isinstance(port, bool) or not isinstance(port, int):
                return None
            if not 1 <= port <= 65_535:
                return None
            return data

    def clear_runtime(self, owner_pid: int | None = None) -> None:
        """Delete only this instance's discovery record.

        During a restart, a replacement process may bind/write runtime.json while
        the old process is still finishing shutdown. The cross-process
        lock makes check+unlink atomic with writes, and the PID check prevents the
        old process from erasing its replacement's record.
        """
        expected_pid = os.getpid() if owner_pid is None else owner_pid
        with self._lock:
            with self._runtime_file_lock():
                try:
                    data = json.loads(self.runtime_path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    return
                if not isinstance(data, dict) or data.get("pid") != expected_pid:
                    return
                try:
                    self.runtime_path.unlink(missing_ok=True)
                except OSError:
                    pass

    @contextmanager
    def _runtime_file_lock(self):
        """Hold the runtime ownership lock without exposing its descriptor."""
        path = self.runtime_path.with_name(".runtime.lock")
        fd = os.open(
            path,
            os.O_RDWR | os.O_CREAT,
            stat.S_IRUSR | stat.S_IWUSR,
        )
        try:
            os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
