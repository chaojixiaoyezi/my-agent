"""LLM: 写入类工具"写出任何字节前失败"的结算（2026-11-27 60 路压测 P1-1 机制 A）。

真机证据：模型把 /Users 下的账户目录名拼错（两种拼法），write_file 的父目录 mkdir 报 PermissionError(13)，
旧路径一律记 TOOL_OPERATION_OUTCOME_UNKNOWN 并阻断整轮（15/43 个回合，19 次 write_file）。

规则（只按结构化阶段事实，不读正文）：
- 建父目录或创建临时文件（第一个字节写出之前）失败，且本次调用写前不存在的父目录仍不存在 → not_started，
  模型可改正路径继续。
- 写字节、fsync、发布（os.replace）阶段失败，或准备阶段已经建出新目录 → 保持原"未知"结局，
  不能把不确定的写入说成没发生（写阶段合同另见 test_tool_slimming_w2_core_contracts）。
"""

from __future__ import annotations

import errno
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.tooling import _filesystem_write as write_module
from agent_py_agent.agent.tooling._filesystem_edit import EditFileTool
from agent_py_agent.agent.tooling._filesystem_write import WriteFileTool
from agent_py_agent.tests._tool_runtime_harness import execute_canonical_test_call

_REAL_MKDIR = Path.mkdir


# LLM: 所有结算断言经 canonical ToolCall 执行链与真实操作账本，不直接调 handler 冒充结算。
# 函数用途: 执行一次写类工具调用并返回结果与账本中的操作状态。
def _invoke(root: Path, tool_name: str, tool, arguments: dict):
    store = LocalStore(root / "operations.db", enable_fts=False)
    result = execute_canonical_test_call(root, tools={tool_name: tool}, tool_name=tool_name, arguments=arguments,
                                         operation_store=store, operation_store_required=True).result
    statuses = [op.status for op in store.list_tool_operations(owner_id="test-owner", run_id="test-run")]
    return result, statuses


# LLM: 只拦截指向拼错目录的 mkdir，其它路径（账本、运行目录）走真实实现。
# 函数用途: 模拟父目录无权限创建（EACCES），可选先建出一级目录再失败以模拟部分创建。
def _deny_mkdir(monkeypatch, *, create_first_level: bool = False):
    def mkdir(self, *args, **kwargs):
        if "typo-home" in self.parts:
            if create_first_level:
                anchor = Path(*self.parts[: self.parts.index("typo-home") + 1])
                _REAL_MKDIR(anchor, exist_ok=True)
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return _REAL_MKDIR(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", mkdir)


# 函数用途: 让写模块创建临时文件时被拒（第一个字节写出之前）。
def _deny_temp_open(monkeypatch):
    def denied(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(write_module, "tempfile", SimpleNamespace(mkstemp=denied))


# 函数用途: 父目录创建被拒且什么都没建：结算为 not_started，账本为 failed，提示改正路径。
def test_parent_mkdir_denied_without_residue_settles_not_started(tmp_path, monkeypatch):
    _deny_mkdir(monkeypatch)
    result, statuses = _invoke(tmp_path, "write_file", WriteFileTool(tmp_path),
                               {"path": "typo-home/project/notes.md", "content": "hello"})
    assert not result.ok
    assert result.error_code == "TOOL_PERMISSION_DENIED"
    assert result.effect_outcome == "not_started"
    assert "Permission denied" in repr(result.content_blocks)
    assert not (tmp_path / "typo-home").exists()
    assert statuses == ["failed"]


# 函数用途: 父目录建出一级后才失败：有新目录留下，证明不成立，保持未知结局。
def test_parent_mkdir_partial_creation_stays_unknown(tmp_path, monkeypatch):
    _deny_mkdir(monkeypatch, create_first_level=True)
    result, statuses = _invoke(tmp_path, "write_file", WriteFileTool(tmp_path),
                               {"path": "typo-home/project/notes.md", "content": "hello"})
    assert not result.ok
    assert result.effect_outcome == "unknown"
    assert (tmp_path / "typo-home").is_dir()
    assert statuses == ["unknown"]


# 函数用途: 已有文件的临时文件创建被拒：没写出任何字节，结算为未开始，目标保持原样。
def test_temp_open_denied_settles_not_started(tmp_path, monkeypatch):
    target = tmp_path / "notes.md"
    target.write_text("old", encoding="utf-8")
    _deny_temp_open(monkeypatch)
    result, statuses = _invoke(tmp_path, "write_file", WriteFileTool(tmp_path), {"path": "notes.md", "content": "new"})
    assert not result.ok and result.error_code == "TOOL_PERMISSION_DENIED"
    assert result.effect_outcome == "not_started"
    assert target.read_text(encoding="utf-8") == "old"
    assert statuses == ["failed"]


# 函数用途: 准备阶段已建出新父目录、随后临时文件创建被拒：本次调用留下了目录，保持未知结局。
def test_temp_open_denied_after_creating_parent_stays_unknown(tmp_path, monkeypatch):
    _deny_temp_open(monkeypatch)
    result, statuses = _invoke(tmp_path, "write_file", WriteFileTool(tmp_path),
                               {"path": "fresh-dir/notes.md", "content": "new"})
    assert not result.ok and result.effect_outcome == "unknown"
    assert (tmp_path / "fresh-dir").is_dir()
    assert statuses == ["unknown"]


# 函数用途: 写临时文件字节时磁盘满（写阶段）：不属于"写出任何字节前"，保持未知结局。
def test_temp_write_failure_stays_unknown(tmp_path, monkeypatch):
    def full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(write_module, "_write_temp_bytes", full)
    result, statuses = _invoke(tmp_path, "write_file", WriteFileTool(tmp_path), {"path": "fresh.md", "content": "x"})
    assert not result.ok and result.effect_outcome == "unknown"
    assert statuses == ["unknown"]


# LLM: 发布（os.replace）已发生后才报错：目标已变，必须保持未知。
# 函数用途: 验证发布后失败仍按未知结算，盲目重放保护不被削弱。
def test_failure_after_publish_stays_unknown(tmp_path, monkeypatch):
    target = tmp_path / "notes.md"
    target.write_text("old", encoding="utf-8")

    class _PublishThenFail:
        def __getattr__(self, name):
            return getattr(os, name)

        @staticmethod
        def replace(src, dst):
            os.replace(src, dst)
            raise OSError(errno.EIO, "post-publish fault")

    monkeypatch.setattr(write_module, "os", _PublishThenFail())
    result, statuses = _invoke(tmp_path, "write_file", WriteFileTool(tmp_path), {"path": "notes.md", "content": "new"})
    assert not result.ok and result.effect_outcome == "unknown"
    assert target.read_text(encoding="utf-8") == "new"
    assert statuses == ["unknown"]


# 函数用途: edit_file 同口径：临时文件创建被拒时结算为未开始，目标保持原样。
def test_edit_file_temp_open_denied_settles_not_started(tmp_path, monkeypatch):
    target = tmp_path / "code.py"
    target.write_text("value = 1\n", encoding="utf-8")
    _deny_temp_open(monkeypatch)
    result, statuses = _invoke(tmp_path, "edit_file", EditFileTool(tmp_path),
                               {"path": "code.py", "old_string": "value = 1", "new_string": "value = 2"})
    assert not result.ok and result.effect_outcome == "not_started"
    assert target.read_text(encoding="utf-8") == "value = 1\n"
    assert statuses == ["failed"]


# LLM: 标记只出现在原子写的准备阶段；类型与 errno 原样保留，写字节阶段的异常不带标记。
# 函数用途: 直接验证 _atomic_write_bytes 的阶段标记与异常身份。
def test_atomic_write_marks_only_pre_byte_failures(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        _deny_temp_open(patch)
        with pytest.raises(PermissionError) as denied:
            write_module._atomic_write_bytes(tmp_path / "a.txt", b"x")
    assert denied.value.errno == errno.EACCES and write_module.write_not_started(denied.value)

    def boom(*_args, **_kwargs):
        raise OSError(errno.EIO, "write-stage")

    monkeypatch.setattr(write_module, "_write_temp_bytes", boom)
    with pytest.raises(OSError) as write_stage:
        write_module._atomic_write_bytes(tmp_path / "b.txt", b"x")
    assert not write_module.write_not_started(write_stage.value)
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".b.txt.")] == []
    assert not write_module.write_not_started(OSError(errno.EACCES, "plain"))
