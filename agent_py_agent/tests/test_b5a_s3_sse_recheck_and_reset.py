"""B5A-S3：SSE 复核周期封顶 2 s、页内降权后不再显示宿主路径、终态尾读发现换尝试时先发 reset。"""
from __future__ import annotations

import json
from types import SimpleNamespace

from agent_py_agent.agent.common.capacity_profile import EVENT_FALLBACK_POLL_MAX_SECONDS
from agent_py_agent.agent.gateway_parts import request_event_routes as routes
from agent_py_agent.agent.gateway_parts.paths import gateway_chunk_path
from agent_py_agent.tests.test_s5_3_sse_auth_epoch import (  # noqa: F401 - request_files 是夹具
    _stream,
    _write_record,
    _write_rows,
    request_files,
)

# 心跳等待记录里允许的显式补查周期（秒）：远大于 D-5 的 2 s 上限。
_EXPLICIT_FALLBACK_POLL_SECONDS = 30.0
_HOST_PATH = "/Users/someone/project/secret-notes.txt"


# 类用途: 记录帧生成器每次等待提示的超时。
class _Signal:
    def __init__(self):
        self.waits = []

    def wait(self, timeout, stop_event=None):
        self.waits.append(timeout)

    def close(self):
        pass


def test_explicit_long_fallback_poll_keeps_sse_recheck_and_wait_within_d5(request_files, monkeypatch):  # noqa: F811
    hub = SimpleNamespace(fallback_poll_seconds=_EXPLICIT_FALLBACK_POLL_SECONDS)
    assert routes._heartbeat_seconds(hub) == EVENT_FALLBACK_POLL_MAX_SECONDS
    assert routes._heartbeat_seconds(SimpleNamespace(fallback_poll_seconds=1.5)) == 1.5
    signal = _Signal()
    monkeypatch.setattr(routes, "hub_for_paths", lambda paths: SimpleNamespace(
        fallback_poll_seconds=_EXPLICIT_FALLBACK_POLL_SECONDS, signal=lambda key: signal))
    _write_rows(request_files, 2)
    handler = SimpleNamespace(headers={}, _auth_middleware=None)
    stream = routes.request_event_frames(handler, SimpleNamespace(paths=request_files), "r")
    assert [next(stream)[0] for _ in range(4)] == ["heartbeat", "progress", "progress", "heartbeat"]
    assert signal.waits == [EVENT_FALLBACK_POLL_MAX_SECONDS]
    stream.close()


def test_permission_downgrade_inside_a_page_hides_host_paths_from_the_next_row(request_files, monkeypatch):  # noqa: F811
    rows = [json.dumps({"kind": "assistant_commentary", "text": f"第{index}行 {_HOST_PATH}"}, ensure_ascii=False)
            for index in range(3)]
    gateway_chunk_path(request_files, "r").write_text("\n".join(rows) + "\n", encoding="utf-8")
    monkeypatch.setattr(routes, "_request_channel", lambda handler: ("alice", "web"))
    granted = {"permission": SimpleNamespace(can_access_all_users=True)}
    monkeypatch.setattr(routes, "_require_access", lambda *args: granted["permission"])
    _, stream = _stream(request_files, recheck_seconds=0)
    assert next(stream)[0] == "heartbeat"
    first = next(stream)
    assert _HOST_PATH in first[1]["event"]["text"]
    granted["permission"] = SimpleNamespace(can_access_all_users=False)
    second = next(stream)
    assert second[0] == "progress" and _HOST_PATH not in second[1]["event"]["text"], second
    assert "secret-notes.txt" in second[1]["event"]["text"]
    stream.close()


def test_attempt_switch_seen_by_the_terminal_tail_read_resets_before_rows_and_terminal(request_files, monkeypatch):  # noqa: F811
    _write_rows(request_files, 2)
    finished = {}

    def result(view, server, *, terminal_only):
        if finished:
            view.result = {"ok": True, "request_id": "r"}

    monkeypatch.setattr(routes, "handle_result", result)
    monkeypatch.setattr(routes, "_request_channel", lambda handler: ("alice", "web"))
    granted = {"permission": SimpleNamespace(can_access_all_users=True)}
    monkeypatch.setattr(routes, "_require_access", lambda *args: granted["permission"])
    _, stream = _stream(request_files, recheck_seconds=0)
    assert [next(stream)[0] for _ in range(3)] == ["heartbeat", "progress", "progress"]
    # 新尝试接管后追加写同一个进度文件并已提交终态；本页读完才见终态，尾读复核尝试号时发现变化。
    # 同时查看者降权：尾读的行同样按最新权限投影，不显示宿主路径。
    _write_record(request_files, "attempt-b")
    with gateway_chunk_path(request_files, "r").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"kind": "assistant_commentary", "text": f"新尝试第0行 {_HOST_PATH}"},
                                ensure_ascii=False) + "\n")
    granted["permission"] = SimpleNamespace(can_access_all_users=False)
    finished["committed"] = True
    frames = list(stream)
    assert [frame[0] for frame in frames] == ["reset", "progress", "progress", "progress", "terminal"], frames
    assert [frame[2].split(":")[2] for frame in frames[1:4]] == ["attempt-b"] * 3
    assert _HOST_PATH not in frames[3][1]["event"]["text"] and "secret-notes.txt" in frames[3][1]["event"]["text"]
