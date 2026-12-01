import json
import os
import threading

import pytest

from agentbar.store import RuntimeStore


@pytest.mark.parametrize(
    "payload",
    [[], "text", {}, {"port": True}, {"port": "8737"}, {"port": 0}, {"port": 65_536}],
)
def test_runtime_reader_rejects_non_object_or_invalid_port(tmp_path, payload):
    st = RuntimeStore(tmp_path)
    st.runtime_path.write_text(json.dumps(payload), encoding="utf-8")

    assert st.read_runtime() is None


def test_runtime_reader_accepts_valid_port(tmp_path):
    st = RuntimeStore(tmp_path)
    st.runtime_path.write_text(json.dumps({"port": 8737, "pid": 123}), encoding="utf-8")

    assert st.read_runtime() == {"port": 8737, "pid": 123}


def test_runtime_clear_only_removes_the_calling_instance_record(tmp_path):
    st = RuntimeStore(tmp_path)
    st.runtime_path.write_text(
        json.dumps({"port": 9001, "pid": 222, "started_at": 1}),
        encoding="utf-8",
    )

    st.clear_runtime(owner_pid=111)
    assert st.read_runtime()["pid"] == 222

    st.clear_runtime(owner_pid=222)
    assert st.read_runtime() is None


def test_old_instance_clear_cannot_erase_concurrent_replacement_runtime(tmp_path):
    old = RuntimeStore(tmp_path)
    replacement = RuntimeStore(tmp_path)
    old.runtime_path.write_text(
        json.dumps({"port": 8737, "pid": 111, "started_at": 1}),
        encoding="utf-8",
    )
    old_holds_lock = threading.Event()
    release_old = threading.Event()
    real_lock = old._runtime_file_lock

    class PausedLock:
        def __enter__(self):
            self.held = real_lock()
            self.held.__enter__()
            old_holds_lock.set()
            assert release_old.wait(2)
            return self

        def __exit__(self, *exc):
            return self.held.__exit__(*exc)

    old._runtime_file_lock = PausedLock
    clearer = threading.Thread(target=lambda: old.clear_runtime(owner_pid=111))
    writer = threading.Thread(target=lambda: replacement.write_runtime(9002))
    clearer.start()
    assert old_holds_lock.wait(2)
    writer.start()
    assert writer.is_alive()  # blocked behind the old process's check+unlink

    release_old.set()
    clearer.join(timeout=2)
    writer.join(timeout=2)

    runtime = replacement.read_runtime()
    assert runtime is not None
    assert runtime["port"] == 9002
    assert runtime["pid"] == os.getpid()
