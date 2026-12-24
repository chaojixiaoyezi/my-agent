"""g166: 飞书用户家目录中对话绑定、对话记录、唤醒、定时任务状态各坏一个时，SimpleAgent 照常启动并完成对话且记录四条 OLDER_SOURCE_HELD。"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest

from agent_py_agent.agent.backends import get_backend
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.request_worker import _resolve_request_agent
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

_LEGACY_MTIME_NS = 1_700_000_000_000_000_000


def _write_legacy(path: Path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    os.utime(path, ns=(_LEGACY_MTIME_NS, _LEGACY_MTIME_NS))


def _feishu_req(user_id: str) -> dict[str, object]:
    return {
        "user_id": user_id,
        "metadata": {"user_id": user_id, "channel": "feishu"},
    }


def test_feishu_user_with_four_damaged_legacy_files_still_chats_and_logs_four_holds(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    home_root = tmp_path / "home"
    alice_home = resolve_owner_home(
        home_root,
        OwnerIdentity.provider_user("feishu", "alice"),
    ).home_dir
    bob_home = resolve_owner_home(
        home_root,
        OwnerIdentity.provider_user("feishu", "bob"),
    ).home_dir

    # 1. 对话绑定（user_conv_channel_bindings）坏一个
    bad_binding = alice_home / "conversations" / "channel_bindings.json"
    bad_binding_bytes = b'{"bindings": {"feishu:c1": '
    _write_legacy(bad_binding, bad_binding_bytes)

    # 2. 对话记录（user_conv_thread）坏一个，其余完好
    bad_thread = alice_home / "conversations" / "threads" / "thread-bad.json"
    bad_thread_bytes = b'{"thread_id": "thread-bad", "owner_id": '
    _write_legacy(bad_thread, bad_thread_bytes)
    good_thread = alice_home / "conversations" / "threads" / "thread-good.json"
    good_thread_bytes = json.dumps(
        {
            "thread_id": "thread-good",
            "owner_id": "feishu:user:alice",
            "owner_home": str(alice_home),
            "title": "healthy thread",
        },
        ensure_ascii=False,
    ).encode("utf-8")
    _write_legacy(good_thread, good_thread_bytes)

    # 3. 一条唤醒（user_wake_normal）坏一个，其余完好
    bad_wake = alice_home / "conversations" / "wake_queue" / "normal" / "wake-bad.json"
    bad_wake_bytes = b'{"wake_signal_id": "wake-bad", '
    _write_legacy(bad_wake, bad_wake_bytes)
    good_wake = alice_home / "conversations" / "wake_queue" / "normal" / "wake-good.json"
    good_wake_bytes = json.dumps(
        {
            "wake_signal_id": "wake-good",
            "thread_id": "thread-good",
            "reason": "scheduled_due",
        },
        ensure_ascii=False,
    ).encode("utf-8")
    _write_legacy(good_wake, good_wake_bytes)

    # 4. 一条定时/会话任务状态（user_conv_session_task）坏一个，其余完好
    bad_task = alice_home / "conversations" / "session_tasks" / "stask-bad.json"
    bad_task_bytes = b'{"task_id": "stask-bad", "status": '
    _write_legacy(bad_task, bad_task_bytes)
    good_task = alice_home / "conversations" / "session_tasks" / "stask-good.json"
    good_task_bytes = json.dumps(
        {
            "task_id": "stask-good",
            "status": "completed",
            "thread_id": "thread-good",
        },
        ensure_ascii=False,
    ).encode("utf-8")
    _write_legacy(good_task, good_task_bytes)

    # 另一位飞书用户 bob 完好，验证不受 alice 坏文件影响
    bob_thread = bob_home / "conversations" / "threads" / "bob-thread.json"
    bob_thread_bytes = json.dumps(
        {
            "thread_id": "bob-thread",
            "owner_id": "feishu:user:bob",
            "owner_home": str(bob_home),
            "title": "bob thread",
        },
        ensure_ascii=False,
    ).encode("utf-8")
    _write_legacy(bob_thread, bob_thread_bytes)

    try:
        with caplog.at_level(logging.ERROR, logger="agent_py_agent.agent.user_space.kept_files"):
            base_agent = SimpleAgent(
                AgentConfig(
                    model_backend="echo",
                    my_agent_home=str(home_root),
                    gateway_per_user_owner_scoping=True,
                    enable_tools=False,
                    enable_plugins=False,
                    prompt_files=[],
                ),
                tmp_path / "ws",
            )
            alice = _resolve_request_agent(base_agent, _feishu_req("alice"))
            alice.backend = get_backend("echo", alice.config)
            reply = alice.run("你好，请回复确认")
            assert isinstance(reply.response, str) and reply.response.strip()

            # 触达 alice 的四类小文件（绑定、对话记录、唤醒、任务状态）
            _ = kept_files.exists(bad_binding)
            _ = kept_files.read(good_thread)
            _ = kept_files.read(good_wake)
            _ = kept_files.read(good_task)

            # 另一位飞书用户 bob 正常启动并对话
            bob = _resolve_request_agent(base_agent, _feishu_req("bob"))
            bob.backend = get_backend("echo", bob.config)
            bob_reply = bob.run("你好，bob 测试")
            assert isinstance(bob_reply.response, str) and bob_reply.response.strip()
            assert kept_files.read(bob_thread) == bob_thread_bytes
            assert not bob_thread.exists()

        # 四份完好的旧文件均已迁入库，磁盘原件已收走
        assert not good_thread.exists()
        assert not good_wake.exists()
        assert not good_task.exists()
        assert kept_files.read(good_thread) == good_thread_bytes
        assert kept_files.read(good_wake) == good_wake_bytes
        assert kept_files.read(good_task) == good_task_bytes

        # 四份损坏文件原样留在原地，一字节未改、未删，且均未导入库
        damaged_pairs = (
            (bad_binding, bad_binding_bytes),
            (bad_thread, bad_thread_bytes),
            (bad_wake, bad_wake_bytes),
            (bad_task, bad_task_bytes),
        )
        for bad_path, expected_bytes in damaged_pairs:
            assert bad_path.is_file(), f"损坏文件应留在原地: {bad_path.name}"
            assert bad_path.read_bytes() == expected_bytes, f"损坏文件内容不应被修改: {bad_path.name}"
            assert not kept_files.exists(bad_path), f"损坏文件不应导入库: {bad_path.name}"

        # 日志中应有四条 OLDER_SOURCE_HELD（对应四份损坏文件）
        held_logs = [
            record.getMessage()
            for record in caplog.records
            if "OLDER_SOURCE_HELD" in record.getMessage()
        ]
        assert len(held_logs) == 4, f"期望 4 条 OLDER_SOURCE_HELD，实际 {len(held_logs)} 条: {held_logs}"
        for bad_path, _ in damaged_pairs:
            assert any(bad_path.name in msg for msg in held_logs), (
                f"日志缺少 {bad_path.name} 的 OLDER_SOURCE_HELD: {held_logs}"
            )
    finally:
        kept_files.close_connections(alice_home, scope="user")
        kept_files.close_connections(bob_home, scope="user")
