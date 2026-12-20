"""Linux: an exited PID has no /proc entry, so its birth token is empty without spawning ps (12-19 shell latency)."""
from pathlib import Path

import pytest

from agent_py_agent.agent.tooling import process_registry as registry

_PID = 424242


class _FakePath:
    def __init__(self, text, *, proc_mounted):
        self._text = str(text)
        self._proc_mounted = proc_mounted

    def read_text(self, *args, **kwargs):
        if self._text == f"/proc/{_PID}/stat":
            raise FileNotFoundError(self._text)
        return Path(self._text).read_text(*args, **kwargs)

    def exists(self):
        if self._text == "/proc/self/stat":
            return self._proc_mounted
        return Path(self._text).exists()


@pytest.fixture
def linux(monkeypatch):
    calls = []

    def fake_ps(argv, **kwargs):
        calls.append(list(argv))

        class Completed:
            returncode = 0
            stdout = "Sat Dec 19 18:00:00 2026\n"

        return Completed()

    monkeypatch.setattr(registry.sys, "platform", "linux")
    monkeypatch.setattr(registry, "_IS_WINDOWS", False)
    monkeypatch.setattr(registry, "_native_posix_probe_enabled", lambda: False)
    monkeypatch.setattr(registry, "spawn_run", fake_ps)
    return calls


def test_exited_pid_with_proc_mounted_spawns_no_ps(linux, monkeypatch):
    monkeypatch.setattr(registry, "Path", lambda text: _FakePath(text, proc_mounted=True))
    assert registry.capture_process_birth_token(_PID) == ""
    assert linux == []


def test_without_proc_the_ps_fallback_is_unchanged(linux, monkeypatch):
    monkeypatch.setattr(registry, "Path", lambda text: _FakePath(text, proc_mounted=False))
    assert registry.capture_process_birth_token(_PID) == "host:Sat Dec 19 18:00:00 2026"
    assert linux == [["ps", "-o", "lstart=", "-p", str(_PID)]]
