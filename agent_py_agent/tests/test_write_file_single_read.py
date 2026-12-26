"""ag14: write_file 覆盖与追加已有文本文件的单遍读取及完整输出一致性测试。"""

from __future__ import annotations

import builtins
import codecs
import io
import json
import os
import re
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from agent_py_agent.agent.common.encoding_detect import (
    decode_bytes,
    detect_line_ending,
    encode_like_original,
)
from agent_py_agent.agent.common.file_version import StaleFileVersionError, file_version
from agent_py_agent.agent.contracts.recovery import RecoveryAction
from agent_py_agent.agent.tooling._filesystem_display import (
    build_text_diff_display,
    build_write_display,
    existing_utf8_text_for_display,
)
from agent_py_agent.agent.tooling._filesystem_read import (
    FileSystemAccessOptions,
    FileSystemTool,
)
from agent_py_agent.agent.tooling._filesystem_write import (
    WriteFileTool,
    WriteFileToolOptions,
)
from agent_py_agent.agent.tooling.file_syntax_diagnostics import (
    FileSyntaxDiagnostics,
    attach_syntax_diagnostics,
    update_syntax_diagnostics,
)
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.tests._tool_runtime_harness import execute_canonical_test_call

EIGHT_MIB = 8 * 1024 * 1024
_JP_SAMPLE = "お得意様各位、平素は格別のご高配を賜り厚く御礼申し上げます。"


def _build_8mb_utf8_bytes() -> bytes:
    # 每行精确 64 字节 UTF-8（含多字节中文与唯一行号），131072 行合计精确 8 MiB。
    data = "".join(
        f"row-{index:06d}: 合成文本记录-utf8-payload-{index:06d}-abcdefgh0123\n"
        for index in range(128 * 1024)
    ).encode("utf-8")
    assert len(data) == EIGHT_MIB
    return data


class _CountedRaw(io.RawIOBase):
    """在缓冲层之下统计从底层描述符实际读出的字节数，并支持首次读完关闭时触发并发修改钩子。"""

    def __init__(
        self,
        raw: io.FileIO,
        meter: Counter[Path],
        path: Path,
        *,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        self._raw = raw
        self._meter = meter
        self._path = path
        self._on_close = on_close
        self._closed_hook_ran = False

    def read(self, size: int = -1) -> bytes | None:
        data = self._raw.read(size)
        if data:
            self._meter[self._path] += len(data)
        return data

    def readinto(self, buffer: Any) -> int | None:
        count = self._raw.readinto(buffer)
        if count:
            self._meter[self._path] += count
        return count

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return self._raw.seekable()

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._raw.seek(offset, whence)

    def tell(self) -> int:
        return self._raw.tell()

    def fileno(self) -> int:
        return self._raw.fileno()

    def close(self) -> None:
        try:
            self._raw.close()
        finally:
            super().close()
            if self._on_close is not None and not self._closed_hook_ran:
                self._closed_hook_ran = True
                self._on_close()


def _install_read_meter(
    monkeypatch: pytest.MonkeyPatch,
    *paths: Path,
    on_first_read_close: Callable[[], None] | None = None,
) -> Counter[Path]:
    measured = {path.resolve() for path in paths}
    meter: Counter[Path] = Counter()
    original_io_open = io.open
    original_os_open = os.open
    original_os_read = os.read
    original_os_pread = getattr(os, "pread", None)
    original_os_close = os.close
    tracked_fds: dict[int, Path] = {}
    # 只核对路径的打开不读正文；“第一次读完”只认真正读到过正文的那一次。
    read_fds: set[int] = set()
    in_io_open = False
    first_hook_armed = on_first_read_close is not None

    def _consume_first_close_hook() -> Callable[[], None] | None:
        nonlocal first_hook_armed
        if not first_hook_armed:
            return None
        first_hook_armed = False
        return on_first_read_close

    def counted_open(
        file: Any,
        mode: str = "r",
        buffering: int = -1,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
        closefd: bool = True,
        opener: Any = None,
    ) -> Any:
        nonlocal in_io_open
        resolved = Path(file).resolve() if isinstance(file, (str, os.PathLike)) else None
        is_read_open = resolved in measured and ("r" in mode or "+" in mode)
        if not is_read_open:
            in_io_open = True
            try:
                return original_io_open(
                    file, mode, buffering, encoding, errors, newline, closefd, opener
                )
            finally:
                in_io_open = False
        assert resolved is not None
        in_io_open = True
        try:
            raw_io = original_io_open(
                file, "rb", buffering=0, closefd=closefd, opener=opener
            )
        finally:
            in_io_open = False
        raw = _CountedRaw(raw_io, meter, resolved, on_close=_consume_first_close_hook())
        if buffering == 0:
            assert "b" in mode
            return raw
        buf_size = buffering if buffering > 1 else io.DEFAULT_BUFFER_SIZE
        stream = io.BufferedReader(raw, buffer_size=buf_size)
        if "b" in mode:
            return stream
        return io.TextIOWrapper(stream, encoding=encoding, errors=errors, newline=newline)

    def counted_os_open(path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        fd = (
            original_os_open(path, flags, mode)
            if dir_fd is None
            else original_os_open(path, flags, mode, dir_fd=dir_fd)
        )
        if not in_io_open and dir_fd is None and isinstance(path, (str, os.PathLike)):
            resolved = Path(path).resolve()
            if resolved in measured and (flags & os.O_ACCMODE) != os.O_WRONLY:
                tracked_fds[fd] = resolved
        return fd

    def counted_os_read(fd: int, length: int) -> bytes:
        data = original_os_read(fd, length)
        resolved = tracked_fds.get(fd)
        if resolved is not None and data:
            meter[resolved] += len(data)
            read_fds.add(fd)
        return data

    def counted_os_close(fd: int) -> None:
        was_read = tracked_fds.pop(fd, None) is not None and fd in read_fds
        read_fds.discard(fd)
        original_os_close(fd)
        if was_read:
            hook = _consume_first_close_hook()
            if hook is not None:
                hook()

    monkeypatch.setattr(io, "open", counted_open)
    monkeypatch.setattr(builtins, "open", counted_open)
    monkeypatch.setattr(os, "open", counted_os_open)
    monkeypatch.setattr(os, "read", counted_os_read)
    monkeypatch.setattr(os, "close", counted_os_close)
    if original_os_pread is not None:
        def counted_os_pread(fd: int, length: int, offset: int) -> bytes:
            data = original_os_pread(fd, length, offset)
            resolved = tracked_fds.get(fd)
            if resolved is not None and data:
                meter[resolved] += len(data)
                read_fds.add(fd)
            return data

        monkeypatch.setattr(os, "pread", counted_os_pread)
    return meter


def _normalize_prompt(text: str, root: Path) -> str:
    normalized = re.sub(r"duration_ms=\d+", "duration_ms=0", text)
    return normalized.replace(str(root.resolve()), "<WORKSPACE>")


class _ReferencePreFixWriteTool(FileSystemTool):
    """按修前原公式计算完整回执的参考工具，用于逐字段核对完整输出与模型可见文本。"""

    def __init__(self, workspace_root: Path, *, syntax_diagnostics: bool = False) -> None:
        access = FileSystemAccessOptions(
            enable_file_syntax_diagnostics=syntax_diagnostics,
        )
        super().__init__(workspace_root, [workspace_root], access)
        real_tool = WriteFileTool(
            workspace_root,
            options=WriteFileToolOptions(access_options=access),
        )
        self.model_spec = real_tool.model_spec
        self.runtime_policy = real_tool.runtime_policy

    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        rel_path = str(params["path"])
        mode = str(params.get("mode") or "overwrite")
        content = str(params["content"])
        target = self.resolve_write_path(rel_path)
        observed = file_version(target)
        try:
            if target.exists():
                original = target.read_bytes()
                encoded = encode_like_original(content, original, append=mode == "append")
            else:
                original = b""
                encoded = content.encode("utf-8")
        except ValueError as exc:
            return ToolHandlerOutcome(
                "write_file",
                False,
                str(exc),
                error_code="TOOL_INVALID_ARGUMENTS",
                effect_outcome="not_started",
                retryable=True,
                recommended_action=RecoveryAction.REPAIR_TOOL_ARGUMENTS.value,
            )
        before_content = existing_utf8_text_for_display(target) if mode == "overwrite" else None
        if file_version(target) != observed:
            exc = StaleFileVersionError(
                "STALE_VERSION: 文件已变化，请重新 read_file 并合并修改，不要重放旧内容"
            )
            return ToolHandlerOutcome(
                "write_file",
                False,
                str(exc),
                error_code="STALE_VERSION",
                next_action='先调 read_file({"path": "shared.txt"}) 核对最新内容和 file_version，再决定如何合并，勿重放旧写入。',
                effect_outcome="not_started",
                retryable=True,
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        final_bytes = (original + encoded) if (mode == "append" and target.exists()) else encoded
        target.write_bytes(final_bytes)
        diagnostics = FileSyntaxDiagnostics() if self.enable_file_syntax_diagnostics else None
        if diagnostics is not None:
            with target.open("rb") as stream:
                obs = diagnostics.observe_candidate(target, stream)
            update_syntax_diagnostics(diagnostics, obs)
        action = "已追加文件" if mode == "append" else "已写入文件"
        envelope: dict[str, Any] = {
            "path": str(target),
            "target_path": str(target),
            "output_path": str(target),
            "artifact_ref": str(target),
            "bytes_written": len(encoded),
            "file_version": file_version(target),
            "display": (
                build_text_diff_display(rel_path, before_content, content)
                if before_content is not None
                else build_write_display(
                    path=rel_path,
                    content=content,
                    mode=mode,
                    bytes_written=len(encoded),
                )
            ),
        }
        outcome = ToolHandlerOutcome("write_file", True, f"{action}: {rel_path}", result_envelope=envelope)
        return attach_syntax_diagnostics(outcome, diagnostics)


def test_overwrite_existing_8mb_utf8_reads_at_most_single_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "existing_8mb.txt"
    initial = _build_8mb_utf8_bytes()
    target.write_bytes(initial)
    size_b = target.stat().st_size
    assert size_b == EIGHT_MIB

    meter = _install_read_meter(monkeypatch, target)
    replacement = "row-000000: 覆盖后的首行内容\nrow-000001: 覆盖后的第二行内容\n"
    result = WriteFileTool(tmp_path).execute({"path": "existing_8mb.txt", "content": replacement})

    assert result.ok is True
    assert meter[target.resolve()] <= int(1.1 * size_b)


def test_append_existing_8mb_utf8_reads_at_most_single_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "existing_8mb.txt"
    initial = _build_8mb_utf8_bytes()
    target.write_bytes(initial)
    size_b = target.stat().st_size
    assert size_b == EIGHT_MIB

    meter = _install_read_meter(monkeypatch, target)
    appended = "## 追加章节\nrow-append: 新增尾部内容\n"
    result = WriteFileTool(tmp_path).execute(
        {"path": "existing_8mb.txt", "mode": "append", "content": appended}
    )

    assert result.ok is True
    assert meter[target.resolve()] <= int(1.1 * size_b)


@pytest.mark.parametrize(
    ("rel_path", "initial_bytes", "mode", "new_content", "syntax_diag"),
    [
        (
            "notes.md",
            "标题\n第一行\n保留行\n结尾\n".encode(),
            "overwrite",
            "标题\n修改后的第一行\n保留行\n新增行\n结尾\n",
            False,
        ),
        (
            "notes.md",
            "标题\n第一行\n".encode(),
            "append",
            "\n## 续写章节\n正文内容\n",
            False,
        ),
        (
            "bom_crlf.ini",
            codecs.BOM_UTF8 + b"key_a=1\r\nkey_b=2\r\n",
            "overwrite",
            "key_a=1\nkey_b=3\n",
            False,
        ),
        (
            "bom_crlf.ini",
            codecs.BOM_UTF8 + b"key_a=1\r\nkey_b=2\r\n",
            "append",
            "key_c=4\n",
            False,
        ),
        (
            "utf16_doc.txt",
            codecs.BOM_UTF16_LE + "甲\r\n乙\r\n".encode("utf-16-le"),
            "overwrite",
            "甲\n丙\n",
            False,
        ),
        (
            "utf16_doc.txt",
            codecs.BOM_UTF16_LE + "甲\r\n乙\r\n".encode("utf-16-le"),
            "append",
            "丁\n",
            False,
        ),
        (
            "jp_notice.txt",
            (_JP_SAMPLE + "\r\n二行目です。\r\n").encode("shift_jis"),
            "overwrite",
            "改定版のお知らせ。\nよろしくお願い申し上げます。\n",
            False,
        ),
        (
            "jp_notice.txt",
            (_JP_SAMPLE + "\r\n二行目です。\r\n").encode("shift_jis"),
            "append",
            "追記のお知らせです。\n",
            False,
        ),
        (
            "config.json",
            b'{"alpha": 1\n',
            "append",
            ', "beta": 2}\n',
            True,
        ),
        (
            "unrepresentable_jp.txt",
            _JP_SAMPLE.encode("shift_jis"),
            "append",
            "emoji 🙂 append",
            False,
        ),
    ],
)
def test_overwrite_and_append_outputs_match_prefix_behavior(
    tmp_path: Path,
    rel_path: str,
    initial_bytes: bytes,
    mode: str,
    new_content: str,
    syntax_diag: bool,
) -> None:
    actual_ws = tmp_path / "actual"
    ref_ws = tmp_path / "ref"
    actual_ws.mkdir()
    ref_ws.mkdir()
    actual_target = actual_ws / rel_path
    ref_target = ref_ws / rel_path
    actual_target.write_bytes(initial_bytes)
    ref_target.write_bytes(initial_bytes)

    actual_tool = WriteFileTool(
        actual_ws,
        options=WriteFileToolOptions(
            access_options=FileSystemAccessOptions(
                enable_file_syntax_diagnostics=syntax_diag,
            )
        ),
    )
    ref_tool = _ReferencePreFixWriteTool(ref_ws, syntax_diagnostics=syntax_diag)
    arguments: dict[str, object] = {"path": rel_path, "mode": mode, "content": new_content}

    actual_exec = execute_canonical_test_call(
        actual_ws,
        tools={"write_file": actual_tool},
        tool_name="write_file",
        arguments=arguments,
        call_id="call-consistency",
        attempt_id="attempt-consistency",
    )
    ref_exec = execute_canonical_test_call(
        ref_ws,
        tools={"write_file": ref_tool},
        tool_name="write_file",
        arguments=arguments,
        call_id="call-consistency",
        attempt_id="attempt-consistency",
    )

    assert actual_target.read_bytes() == ref_target.read_bytes()
    assert decode_bytes(actual_target.read_bytes()) == decode_bytes(ref_target.read_bytes())
    assert detect_line_ending(actual_target.read_bytes()) == detect_line_ending(ref_target.read_bytes())

    actual_res = actual_exec.result
    ref_res = ref_exec.result
    assert actual_res.ok == ref_res.ok
    assert actual_res.status == ref_res.status
    assert actual_res.error_code == ref_res.error_code
    assert actual_res.effect_outcome == ref_res.effect_outcome
    assert actual_res.retryable == ref_res.retryable
    assert actual_res.recommended_action == ref_res.recommended_action
    assert _normalize_prompt(actual_res.output, actual_ws) == _normalize_prompt(ref_res.output, ref_ws)
    assert _normalize_prompt(actual_res.render_for_model_prompt(), actual_ws) == _normalize_prompt(
        ref_res.render_for_model_prompt(), ref_ws
    )

    if actual_res.ok:
        actual_details = dict(actual_res.metadata["handler_details"])
        ref_details = dict(ref_res.metadata["handler_details"])
        assert actual_details.pop("file_version") == file_version(actual_target)
        assert ref_details.pop("file_version") == file_version(ref_target)
        assert bool(actual_details.pop("workspace_ref", None)) == bool(
            ref_details.pop("workspace_ref", None)
        )
        for key in ("path", "target_path", "output_path", "artifact_ref", "resolved_path"):
            assert actual_details.pop(key) == str(actual_target.resolve())
            assert ref_details.pop(key) == str(ref_target.resolve())
        actual_normalized = json.loads(
            json.dumps(actual_details, ensure_ascii=False).replace(
                str(actual_ws.resolve()), "<WORKSPACE>"
            )
        )
        ref_normalized = json.loads(
            json.dumps(ref_details, ensure_ascii=False).replace(
                str(ref_ws.resolve()), "<WORKSPACE>"
            )
        )
        assert actual_normalized == ref_normalized


def test_8mb_utf8_overwrite_and_append_full_output_consistency(tmp_path: Path) -> None:
    initial = _build_8mb_utf8_bytes()
    for mode, content in (
        ("overwrite", "row-000000: 替换后首行\nrow-000001: 替换后次行\n"),
        ("append", "row-131072: 追加尾行-utf8-payload\n"),
    ):
        actual_ws = tmp_path / f"actual_{mode}"
        ref_ws = tmp_path / f"ref_{mode}"
        actual_ws.mkdir()
        ref_ws.mkdir()
        actual_target = actual_ws / "large.txt"
        ref_target = ref_ws / "large.txt"
        actual_target.write_bytes(initial)
        ref_target.write_bytes(initial)

        arguments: dict[str, object] = {"path": "large.txt", "mode": mode, "content": content}
        actual_res = execute_canonical_test_call(
            actual_ws,
            tools={"write_file": WriteFileTool(actual_ws)},
            tool_name="write_file",
            arguments=arguments,
            call_id=f"call-{mode}",
            attempt_id=f"attempt-{mode}",
        ).result
        ref_res = execute_canonical_test_call(
            ref_ws,
            tools={"write_file": _ReferencePreFixWriteTool(ref_ws)},
            tool_name="write_file",
            arguments=arguments,
            call_id=f"call-{mode}",
            attempt_id=f"attempt-{mode}",
        ).result

        assert actual_res.ok is True
        assert actual_target.read_bytes() == ref_target.read_bytes()
        assert _normalize_prompt(actual_res.render_for_model_prompt(), actual_ws) == _normalize_prompt(
            ref_res.render_for_model_prompt(), ref_ws
        )
        assert (
            actual_res.metadata["handler_details"]["display"]
            == ref_res.metadata["handler_details"]["display"]
        )
        assert (
            actual_res.metadata["handler_details"]["bytes_written"]
            == ref_res.metadata["handler_details"]["bytes_written"]
        )


@pytest.mark.parametrize("mode", ["overwrite", "append"])
def test_concurrent_modification_between_read_and_write_reports_stale_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    actual_ws = tmp_path / "actual"
    ref_ws = tmp_path / "ref"
    actual_ws.mkdir()
    ref_ws.mkdir()
    target = actual_ws / "shared.txt"
    ref_target = ref_ws / "shared.txt"
    initial_bytes = "初始第一行\n初始第二行\n".encode()
    target.write_bytes(initial_bytes)
    ref_target.write_bytes(initial_bytes)
    external_bytes = "外部写者在读后写前抢先写入的新内容\n第二行\n第三行\n".encode()

    def modify_actual_between_read_and_write() -> None:
        rival = actual_ws / "rival.swap"
        rival.write_bytes(external_bytes)
        os.replace(rival, target)

    def modify_ref_between_read_and_write() -> None:
        rival = ref_ws / "rival.swap"
        rival.write_bytes(external_bytes)
        os.replace(rival, ref_target)

    with monkeypatch.context() as mp_actual:
        meter = _install_read_meter(
            mp_actual,
            target,
            on_first_read_close=modify_actual_between_read_and_write,
        )
        result = execute_canonical_test_call(
            actual_ws,
            tools={"write_file": WriteFileTool(actual_ws)},
            tool_name="write_file",
            arguments={"path": "shared.txt", "mode": mode, "content": "本次尝试写入的内容\n"},
            call_id=f"call-conflict-{mode}",
            attempt_id=f"attempt-conflict-{mode}",
        ).result

    with monkeypatch.context() as mp_ref:
        _install_read_meter(
            mp_ref,
            ref_target,
            on_first_read_close=modify_ref_between_read_and_write,
        )
        ref_result = execute_canonical_test_call(
            ref_ws,
            tools={"write_file": _ReferencePreFixWriteTool(ref_ws)},
            tool_name="write_file",
            arguments={"path": "shared.txt", "mode": mode, "content": "本次尝试写入的内容\n"},
            call_id=f"call-conflict-{mode}",
            attempt_id=f"attempt-conflict-{mode}",
        ).result

    assert meter[target.resolve()] > 0
    assert result.ok is False
    assert result.status == ref_result.status == "failed"
    assert result.error_code == ref_result.error_code == "STALE_VERSION"
    assert result.effect_outcome == ref_result.effect_outcome == "not_started"
    assert result.retryable == ref_result.retryable
    assert result.recommended_action == ref_result.recommended_action
    assert result.output == ref_result.output
    assert _normalize_prompt(result.render_for_model_prompt(), actual_ws) == _normalize_prompt(
        ref_result.render_for_model_prompt(), ref_ws
    )
    assert target.read_bytes() == external_bytes
    assert [item.name for item in actual_ws.iterdir() if item.name.startswith(".shared.txt.")] == []
