from __future__ import annotations

import json
import os
import stat
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_loop.round_execution import (
    ToolProgressEvent,
    _structured_tool_progress,
)
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.common import log_redaction, nofollow_fs
from agent_py_agent.agent.conversation import display_archive as conv_display_archive
from agent_py_agent.agent.conversation.background_publication_gate import PublicationGate
from agent_py_agent.agent.conversation.background_transcript import BackgroundTranscriptSink
from agent_py_agent.agent.conversation.channels import INTERNAL_SIGNAL_PREFIXES, project_user_reply
from agent_py_agent.agent.conversation.display_archive import (
    DISPLAY_ARCHIVE_SCHEMA,
    DISPLAY_PAGE_CHARS,
    DISPLAY_PAGE_ROWS_COUNT,
    DISPLAY_ROW_CHARS,
    archive_display_rows,
    display_archive_dir,
    read_display_archive_page,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.tooling import mcp_client
from agent_py_agent.agent.tooling.runtime_contracts import ToolResult, ToolSuccessFacts
from agent_py_agent.tests.test_tool_round_execution import _canonical_calls, _round_request


def _make_store_and_thread(root: Path) -> tuple[SimpleNamespace, ConversationStore, str]:
    store = ConversationStore(root)
    thread = store.threads.get_or_create({"canonical_user_id": "synthetic-owner"})
    agent = SimpleNamespace(conversation_store=store)
    return agent, store, thread.thread_id


def _padded_write_line(number: int, target_row_chars: int = 1_200) -> str:
    prefix = f"{number} "
    head = f"    row-{number:04d}: "
    fill_len = target_row_chars - len(prefix) - len(head)
    unit = "界x"
    body = (unit * ((fill_len // len(unit)) + 2))[:fill_len]
    line = head + body
    assert len(prefix + line) == target_row_chars
    return line


def _synthetic_write_display_for_pages(page_count: int) -> dict[str, object]:
    # 第 0 页容纳 1 条路径 header（19 字符）+ 9 条 1200 字符行（共 10819 字符）；
    # 后续每页精确容纳 10 条 1200 字符行（12000 字符）。
    line_total = 10 * page_count - 1
    lines = [_padded_write_line(number) for number in range(1, line_total + 1)]
    return {
        "kind": "write",
        "path": "synthetic/module.py",
        "lines": lines,
        "total_lines": len(lines),
    }


def _synthetic_rich_20_page_display() -> tuple[dict[str, object], list[dict[str, str]]]:
    # 包含 >2000 字符多段 Unicode/缩进行（拆成 3 个分片）、空行、普通代码行及超出 180 行预览尾行，总计精确 20 页。
    prefix_1 = "1 "
    unicode_unit = "    中🙂e\u0301\t "
    target_1 = 4_500 - len(prefix_1)
    line_1 = (unicode_unit * ((target_1 // len(unicode_unit)) + 2))[:target_1]
    assert len(prefix_1 + line_1) == 4_500

    lines: list[str] = [line_1, ""]
    for number in range(3, 199):
        lines.append(_padded_write_line(number))

    display = {
        "kind": "write",
        "path": "synthetic/module.py",
        "lines": lines,
        "total_lines": len(lines),
    }
    expected_rows: list[dict[str, str]] = [{"kind": "header", "text": "synthetic/module.py"}]
    for number, text in enumerate(lines, 1):
        expected_rows.append({"kind": "text", "text": f"{number} {text}"})
    return display, expected_rows


def _build_finished_write_event(
    agent: SimpleNamespace,
    thread_id: str,
    display: dict[str, object],
    *,
    on_chunk: object = None,
) -> ToolProgressEvent:
    attrs = {"conversation_thread_id": thread_id, "agent_thread_id": thread_id}
    params = SimpleNamespace(tool_context=[], task_attributes=attrs, on_chunk=on_chunk, effective_on_chunk=on_chunk)
    call = _canonical_calls([{"tool": "write_file", "path": "synthetic/module.py"}])[0]
    request = _round_request(
        agent=agent,
        params=params,
        tool_rounds=1,
        response=ModelResponse(text="", backend="test"),
        calls=[{"tool": "write_file", "path": "synthetic/module.py"}],
        execute_one=lambda _: None,
        record_one=lambda _: None,
    )
    result = ToolResult.succeeded(
        call,
        "ok",
        facts=ToolSuccessFacts(metadata={"handler_details": {"display": display}}),
    )
    return ToolProgressEvent(request, 0, call, "finished", "完成", result=result)


def _reference_expected_archive_bytes(
    *,
    archive_id: str,
    thread_id: str,
    public_rows: list[dict[str, str]],
) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    page: list[dict[str, object]] = []
    page_chars = page_index = row_count = char_count = 0
    for row_index, raw in enumerate(public_rows):
        text = raw["text"]
        kind = str(raw.get("kind") or "text")[:48]
        part_count = max(1, (len(text) + DISPLAY_ROW_CHARS - 1) // DISPLAY_ROW_CHARS)
        for part_index in range(part_count):
            chunk = text[part_index * DISPLAY_ROW_CHARS : (part_index + 1) * DISPLAY_ROW_CHARS]
            if page and (
                len(page) >= DISPLAY_PAGE_ROWS_COUNT or page_chars + len(chunk) > DISPLAY_PAGE_CHARS
            ):
                files[f"{page_index}.json"] = json.dumps(
                    {"rows": page}, ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")
                page_index += 1
                page, page_chars = [], 0
            page.append(
                {
                    "kind": kind,
                    "text": chunk,
                    "row_index": row_index,
                    "part_index": part_index,
                    "part_count": part_count,
                }
            )
            page_chars += len(chunk)
        row_count += 1
        char_count += len(text)
    if page or not page_index:
        files[f"{page_index}.json"] = json.dumps(
            {"rows": page}, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        page_index += 1
    manifest = {
        "schema": DISPLAY_ARCHIVE_SCHEMA,
        "archive_id": archive_id,
        "thread_id": thread_id,
        "page_count": page_index,
        "row_count": row_count,
        "char_count": char_count,
    }
    files["manifest.json"] = json.dumps(
        manifest, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return files


class _ArchiveSyscallRecorder:
    def __init__(self, archive_root: Path) -> None:
        self.archive_root = Path(os.path.abspath(str(archive_root)))
        self.dir_opens: list[Path] = []
        self.leaf_events: list[tuple[str, str]] = []
        self._live_dir_fds: dict[int, Path] = {}
        self._live_leaf_fds: dict[int, str] = {}

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        original_open = os.open
        original_close = os.close
        original_fsync = os.fsync
        original_fstat = os.fstat
        o_directory = getattr(os, "O_DIRECTORY", 0)

        def tracked_open(path, flags, *args, **kwargs):
            dir_fd = kwargs.get("dir_fd")
            fd = original_open(path, flags, *args, **kwargs)
            logical: Path | None = None
            raw_path = os.fsdecode(path)
            if dir_fd is not None and dir_fd in self._live_dir_fds:
                logical = self._live_dir_fds[dir_fd] / raw_path
            elif dir_fd is None:
                candidate = Path(os.path.abspath(raw_path))
                if candidate == self.archive_root or candidate.is_relative_to(self.archive_root):
                    logical = candidate
            if logical is not None:
                is_dir = bool(flags & o_directory) or stat.S_ISDIR(original_fstat(fd).st_mode)
                if is_dir:
                    self.dir_opens.append(logical)
                    self._live_dir_fds[fd] = logical
                else:
                    rel_parts = logical.relative_to(self.archive_root).parts
                    # 只记录归档 UUID 目录内的页面与 manifest 文件，排除根级路由清单文件。
                    if len(rel_parts) >= 2 and not logical.name.startswith("."):
                        self._live_leaf_fds[fd] = logical.name
                        self.leaf_events.append(("open", logical.name))
            return fd

        def tracked_fsync(fd: int) -> None:
            name = self._live_leaf_fds.get(fd)
            if name is not None:
                self.leaf_events.append(("fsync", name))
            original_fsync(fd)

        def tracked_close(fd: int) -> None:
            self._live_dir_fds.pop(fd, None)
            self._live_leaf_fds.pop(fd, None)
            original_close(fd)

        monkeypatch.setattr(os, "open", tracked_open)
        monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {tracked_open})
        monkeypatch.setattr(os, "fsync", tracked_fsync)
        monkeypatch.setattr(os, "close", tracked_close)


def _disable_dir_fd(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (nofollow_fs, conv_display_archive):
        if hasattr(module, "_supports_dir_fd"):
            monkeypatch.setattr(module, "_supports_dir_fd", lambda: False)
    if not hasattr(conv_display_archive, "_supports_dir_fd") and hasattr(
        conv_display_archive, "_OPEN_BY_DIR_FD"
    ):
        monkeypatch.setattr(conv_display_archive, "_OPEN_BY_DIR_FD", False)


def test_display_archive_dir_chain_open_count_is_constant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. 冷启动归档根：20 页与 40 页在归档目录链上的 os.open 次数应为同一常数。
    cold_counts: dict[int, int] = {}
    for pages in (20, 40):
        agent, store, thread_id = _make_store_and_thread(tmp_path / f"cold-{pages}")
        event = _build_finished_write_event(
            agent, thread_id, _synthetic_write_display_for_pages(pages)
        )
        recorder = _ArchiveSyscallRecorder(store.storage.root / "display_archives")
        with monkeypatch.context() as patch_ctx:
            recorder.install(patch_ctx)
            payload = _structured_tool_progress(event, "write_file", "synthetic/module.py")
        ref = payload["display_archive_ref"]
        assert ref["page_count"] == pages
        cold_counts[pages] = len(recorder.dir_opens)

    # 刚看过、确实没变的目录可以少开一次，机器慢时会这样；只不许随页数变多。
    assert max(cold_counts.values()) <= 4, cold_counts

    # 2. 已初始化路由清单并读热清单签名的归档根：20 页与 40 页均只打开归档目录链一次（root -> bucket -> archive_id 共 3 次），
    #    同时不重复对已投影展示行做二次脱敏投影或待决队列逐行 JSON 序列化。
    agent, store, thread_id = _make_store_and_thread(tmp_path / "warm")
    archive_display_rows(agent, thread_id=thread_id, rows=[{"kind": "text", "text": "warmup-create"}])
    archive_display_rows(agent, thread_id=thread_id, rows=[{"kind": "text", "text": "warmup-read"}])

    warm_counts: dict[int, int] = {}
    redaction_counts: dict[int, int] = {}
    for pages in (20, 40):
        event = _build_finished_write_event(
            agent, thread_id, _synthetic_write_display_for_pages(pages)
        )
        recorder = _ArchiveSyscallRecorder(store.storage.root / "display_archives")
        redaction_calls = 0
        original_redact = log_redaction.redact_sensitive_output_text

        def counted_redact(*args, **kwargs):
            nonlocal redaction_calls
            redaction_calls += 1
            return original_redact(*args, **kwargs)

        with monkeypatch.context() as patch_ctx:
            recorder.install(patch_ctx)
            patch_ctx.setattr(log_redaction, "redact_sensitive_output_text", counted_redact)
            patch_ctx.setattr(mcp_client, "redact_sensitive_output_text", counted_redact)
            payload = _structured_tool_progress(event, "write_file", "synthetic/module.py")
        ref = payload["display_archive_ref"]
        assert ref["page_count"] == pages
        warm_counts[pages] = len(recorder.dir_opens)
        redaction_counts[pages] = redaction_calls

    assert max(warm_counts.values()) <= 3, warm_counts
    # 20 页共 200 条公开行（加 1 条 detail 摘要），每条最多做一次公开文本脱敏投影。
    assert redaction_counts[20] <= 205

    # 3. 待决发布门路径：暂存 20 页展示行不做逐行 json.dumps，发布时同样复用单次归档目录描述符。
    gate = PublicationGate("synthetic-pending-20p")
    sink = BackgroundTranscriptSink(
        agent, thread_id=thread_id, task_id="task-20p", publication_gate=gate
    )
    pending_event = _build_finished_write_event(
        agent, thread_id, _synthetic_write_display_for_pages(20), on_chunk=sink
    )
    dumps_calls = 0
    original_dumps = json.dumps

    def counted_dumps(*args, **kwargs):
        nonlocal dumps_calls
        dumps_calls += 1
        return original_dumps(*args, **kwargs)

    with monkeypatch.context() as patch_ctx:
        patch_ctx.setattr(json, "dumps", counted_dumps)
        pending_payload = _structured_tool_progress(
            pending_event, "write_file", "synthetic/module.py"
        )
    assert pending_payload["display_archive_ref"]["schema"] == "display_archive_pending.v1"
    assert dumps_calls == 0

    sink.write_progress(pending_payload)
    pending_recorder = _ArchiveSyscallRecorder(store.storage.root / "display_archives")
    with monkeypatch.context() as patch_ctx:
        pending_recorder.install(patch_ctx)
        sink.resolve_publication("verified")
    assert len(pending_recorder.dir_opens) <= 3, pending_recorder.dir_opens


@pytest.mark.parametrize("use_dir_fd", [True, False], ids=["dir_fd", "no_dir_fd"])
def test_display_archive_files_order_manifest_and_portable_consistency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_dir_fd: bool
) -> None:
    if not use_dir_fd:
        _disable_dir_fd(monkeypatch)

    agent, store, thread_id = _make_store_and_thread(tmp_path / f"mode-{use_dir_fd}")
    display, expected_public_rows = _synthetic_rich_20_page_display()
    event = _build_finished_write_event(agent, thread_id, display)
    archive_root = store.storage.root / "display_archives"
    recorder = _ArchiveSyscallRecorder(archive_root)
    recorder.install(monkeypatch)

    payload = _structured_tool_progress(event, "write_file", "synthetic/module.py")
    ref = payload["display_archive_ref"]
    assert ref["page_count"] == 20
    assert ref["row_count"] == len(expected_public_rows)
    assert len(payload["display"]["lines"]) == 180
    assert payload["display"]["hidden_lines"] == len(display["lines"]) - 180

    archive_dir = display_archive_dir(archive_root, str(ref["archive_id"]))
    expected_files = _reference_expected_archive_bytes(
        archive_id=str(ref["archive_id"]),
        thread_id=thread_id,
        public_rows=expected_public_rows,
    )
    assert {entry.name for entry in archive_dir.iterdir()} == set(expected_files)

    expected_order = [
        *(
            step
            for page_idx in range(20)
            for step in (("open", f"{page_idx}.json"), ("fsync", f"{page_idx}.json"))
        ),
        ("open", "manifest.json"),
        ("fsync", "manifest.json"),
    ]
    assert recorder.leaf_events == expected_order

    for filename, expected_raw in expected_files.items():
        actual_raw = (archive_dir / filename).read_bytes()
        assert actual_raw == expected_raw
        parsed = json.loads(actual_raw.decode("utf-8"))
        if filename == "manifest.json":
            assert list(parsed.keys()) == [
                "schema",
                "archive_id",
                "thread_id",
                "page_count",
                "row_count",
                "char_count",
            ]
            assert parsed == ref
        else:
            assert list(parsed.keys()) == ["rows"]
            for item in parsed["rows"]:
                assert list(item.keys()) == [
                    "kind",
                    "text",
                    "row_index",
                    "part_index",
                    "part_count",
                ]

    restored = ["" for _ in expected_public_rows]
    restored_kinds = ["" for _ in expected_public_rows]
    for page_idx in range(20):
        page_data = read_display_archive_page(store, ref, page_idx)
        assert page_data["ok"] is True
        assert page_data["page_index"] == page_idx
        assert page_data["page_count"] == 20
        for row in page_data["rows"]:
            idx = row["row_index"]
            restored[idx] += row["text"]
            restored_kinds[idx] = row["kind"]
    assert [
        {"kind": kind, "text": text}
        for kind, text in zip(restored_kinds, restored, strict=True)
    ] == expected_public_rows


def test_display_archive_dirfd_and_portable_outputs_match_each_other_and_pending_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    display, expected_public_rows = _synthetic_rich_20_page_display()

    # dir_fd 路径
    agent_fd, store_fd, thread_fd = _make_store_and_thread(tmp_path / "with-dirfd")
    payload_fd = _structured_tool_progress(
        _build_finished_write_event(agent_fd, thread_fd, display),
        "write_file",
        "synthetic/module.py",
    )
    ref_fd = payload_fd["display_archive_ref"]
    dir_with_fd = display_archive_dir(
        store_fd.storage.root / "display_archives", str(ref_fd["archive_id"])
    )

    # 待决发布门路径（20 页在 pending 暂存后再 verified 落盘）
    gate = PublicationGate("synthetic-20p-consistency")
    sink = BackgroundTranscriptSink(
        agent_fd, thread_id=thread_fd, task_id="task-consistency", publication_gate=gate
    )
    pending_payload = _structured_tool_progress(
        _build_finished_write_event(agent_fd, thread_fd, display, on_chunk=sink),
        "write_file",
        "synthetic/module.py",
    )
    sink.write_progress(pending_payload)
    sink.resolve_publication("verified")
    conv_ref = sink._tool_archive_refs[pending_payload["display_archive_ref"]["publication_token"]]
    assert conv_ref["page_count"] == 20
    dir_pending = display_archive_dir(
        store_fd.storage.root / "display_archives", str(conv_ref["archive_id"])
    )

    # 模拟不支持 dir_fd 的平台
    with monkeypatch.context() as patch_ctx:
        _disable_dir_fd(patch_ctx)
        agent_no, store_no, thread_no = _make_store_and_thread(tmp_path / "without-dirfd")
        payload_no = _structured_tool_progress(
            _build_finished_write_event(agent_no, thread_no, display),
            "write_file",
            "synthetic/module.py",
        )
        ref_no = payload_no["display_archive_ref"]
        dir_without_fd = display_archive_dir(
            store_no.storage.root / "display_archives", str(ref_no["archive_id"])
        )
        pages_no = [read_display_archive_page(store_no, ref_no, idx)["rows"] for idx in range(20)]

    assert payload_fd["display"] == payload_no["display"]
    for page_idx in range(20):
        name = f"{page_idx}.json"
        raw_fd = (dir_with_fd / name).read_bytes()
        raw_no = (dir_without_fd / name).read_bytes()
        raw_pending = (dir_pending / name).read_bytes()
        assert raw_fd == raw_no == raw_pending
        assert json.loads(raw_fd.decode("utf-8"))["rows"] == pages_no[page_idx]

    for manifest_dir, expected_ref in (
        (dir_with_fd, ref_fd),
        (dir_without_fd, ref_no),
        (dir_pending, conv_ref),
    ):
        manifest = json.loads((manifest_dir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest == expected_ref
        assert manifest["page_count"] == 20
        assert manifest["row_count"] == len(expected_public_rows)


def _baseline_e137abcac_public_text(
    event: ToolProgressEvent,
    value: object,
    *,
    max_chars: int | None,
) -> str:
    text = mcp_client.sanitize_credentials(str(value or ""))
    if any(marker in text for marker in INTERNAL_SIGNAL_PREFIXES):
        return "（内部运行状态已省略）"
    owner_home = str(
        getattr(getattr(event.request.agent, "home_paths", None), "owner_home_dir", "") or ""
    )
    if owner_home:
        text = text.replace(owner_home, "~/.my-agent/owner")
    projected = project_user_reply(text).content
    text = text if max_chars is None and projected == text.strip() else projected
    if max_chars is None or len(text) <= max_chars:
        return text
    keep_head = max_chars * 2 // 3
    keep_tail = max_chars - keep_head
    return f"{text[:keep_head]}\n…（内容过长，已省略）…\n{text[-keep_tail:]}"


def _baseline_e137abcac_display(
    event: ToolProgressEvent,
    value: dict[str, object],
) -> dict[str, object]:
    kind = str(value.get("kind") or "").strip().lower()
    if kind == "diff":
        rows: list[dict[str, object]] = []
        raw_rows = value.get("lines")
        assert isinstance(raw_rows, list)
        for raw in raw_rows[:180]:
            if not isinstance(raw, dict):
                continue
            row_kind = str(raw.get("kind") or "context").strip().lower()
            if row_kind not in {"header", "context", "add", "remove"}:
                row_kind = "context"
            rows.append(
                {
                    "kind": row_kind,
                    "old_line": raw.get("old_line"),
                    "new_line": raw.get("new_line"),
                    "text": _baseline_e137abcac_public_text(
                        event, raw.get("text"), max_chars=360
                    ),
                }
            )
        return {
            "kind": "diff",
            "path": _baseline_e137abcac_public_text(event, value.get("path"), max_chars=240),
            "lines_added": int(value.get("lines_added") or 0),
            "lines_removed": int(value.get("lines_removed") or 0),
            "lines": rows,
            "hidden_lines": int(value.get("hidden_lines") or 0) + max(0, len(raw_rows) - 180),
        }
    if kind == "write":
        raw_lines = value.get("lines")
        assert isinstance(raw_lines, list)
        return {
            "kind": "write",
            "path": _baseline_e137abcac_public_text(event, value.get("path"), max_chars=240),
            "mode": str(value.get("mode") or "overwrite")[:16],
            "bytes": int(value.get("bytes") or 0),
            "binary": value.get("binary") is True,
            "total_lines": int(value.get("total_lines") or 0),
            "lines": [
                _baseline_e137abcac_public_text(event, line, max_chars=360)
                for line in raw_lines[:180]
            ],
            "hidden_lines": int(value.get("hidden_lines") or 0) + max(0, len(raw_lines) - 180),
        }
    assert kind == "patch"
    raw_files = value.get("files")
    assert isinstance(raw_files, list)
    files: list[dict[str, object]] = []
    for raw_file in raw_files[:20]:
        assert isinstance(raw_file, dict)
        projected = _baseline_e137abcac_display(event, raw_file)
        if projected.get("kind") == "diff":
            files.append(projected)
    return {
        "kind": "patch",
        "files": files,
        "hidden_files": int(value.get("hidden_files") or 0) + max(0, len(raw_files) - 20),
    }


def _baseline_e137abcac_raw_rows(display: dict[str, object]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    kind = display.get("kind")
    if display.get("path"):
        out.append({"kind": "header", "text": str(display["path"])})
    if kind == "patch":
        raw_files = display.get("files")
        assert isinstance(raw_files, list)
        for item in raw_files:
            if isinstance(item, dict):
                out.extend(_baseline_e137abcac_raw_rows(item))
    if kind == "diff":
        raw_lines = display.get("lines")
        assert isinstance(raw_lines, list)
        for row in raw_lines:
            if isinstance(row, dict):
                row_kind = str(row.get("kind") or "context")
                mark = "+" if row_kind == "add" else "-" if row_kind == "remove" else " "
                number = row.get("new_line") if mark == "+" else row.get("old_line")
                out.append(
                    {"kind": row_kind, "text": f"{number or ''} {mark} {row.get('text') or ''}"}
                )
    if kind == "write":
        raw_lines = display.get("lines")
        assert isinstance(raw_lines, list)
        for number, text in enumerate(raw_lines, 1):
            out.append({"kind": "text", "text": f"{number} {text}"})
    for field in ("hidden_lines", "hidden_files"):
        if display.get(field):
            out.append(
                {
                    "kind": "notice",
                    "text": f"执行工具已省略 {display[field]} 项，归档不能恢复未提供的原文。",
                }
            )
    return out


def _baseline_e137abcac_safe_rows(
    event: ToolProgressEvent,
    display: dict[str, object],
) -> list[dict[str, str]]:
    return [
        {
            "kind": row["kind"],
            "text": _baseline_e137abcac_public_text(event, row["text"], max_chars=None),
        }
        for row in _baseline_e137abcac_raw_rows(display)
    ]


def _read_archived_rows(store: ConversationStore, ref: Mapping[str, object]) -> list[dict[str, str]]:
    page_count = int(ref["page_count"])
    row_count = int(ref["row_count"])
    texts = ["" for _ in range(row_count)]
    kinds = ["" for _ in range(row_count)]
    for page_idx in range(page_count):
        page = read_display_archive_page(store, dict(ref), page_idx)
        for row in page["rows"]:
            idx = row["row_index"]
            texts[idx] += row["text"]
            kinds[idx] = row["kind"]
    return [{"kind": kind, "text": text} for kind, text in zip(kinds, texts, strict=True)]


def test_write_diff_patch_protocol_leading_lines_match_baseline_verbatim(
    tmp_path: Path,
) -> None:
    special_samples = {
        2: "    <tool_call>",
        3: "    <ns:tag>alpha",
        4: '    <tag_with_underscore id="1">beta',
        5: "    【逐条结论|结论项",
        182: "    <tool_call>",
        183: "    <ns:tag>omega",
        184: '    <tag_with_underscore id="2">delta',
        185: "    【逐条结论|尾部结论项",
    }
    source_lines = [
        special_samples.get(number, f"    value_{number} = {number}")
        for number in range(1, 206)
    ]

    # 1. write 预览与归档逐字等于 e137abcac
    agent_w, store_w, thread_w = _make_store_and_thread(tmp_path / "write-case")
    write_display: dict[str, object] = {
        "kind": "write",
        "path": "synthetic/protocol_lines.py",
        "lines": list(source_lines),
        "total_lines": len(source_lines),
    }
    write_event = _build_finished_write_event(agent_w, thread_w, write_display)
    write_result = _structured_tool_progress(write_event, "write_file", "synthetic/protocol_lines.py")
    assert write_result["display"] == _baseline_e137abcac_display(write_event, write_display)
    write_rows = _read_archived_rows(store_w, write_result["display_archive_ref"])
    assert write_rows == _baseline_e137abcac_safe_rows(write_event, write_display)

    # 写死改前关键行输出：预览前 180 行中的行首标签行剥为空串，归档中前 180 行与 180 行后具有完全一致的行号前缀行为
    assert write_result["display"]["lines"][1:5] == ["", "", "", ""]
    assert write_rows[2:6] == [
        {"kind": "text", "text": "2"},
        {"kind": "text", "text": "3     <ns:tag>alpha"},
        {"kind": "text", "text": '4     <tag_with_underscore id="1">beta'},
        {"kind": "text", "text": "5     【逐条结论|结论项"},
    ]
    assert write_rows[182:186] == [
        {"kind": "text", "text": "182"},
        {"kind": "text", "text": "183     <ns:tag>omega"},
        {"kind": "text", "text": '184     <tag_with_underscore id="2">delta'},
        {"kind": "text", "text": "185     【逐条结论|尾部结论项"},
    ]

    # 2. diff 预览与归档逐字等于 e137abcac
    diff_lines: list[dict[str, object]] = [
        {
            "kind": "add" if number in special_samples else "context",
            "old_line": None if number in special_samples else number,
            "new_line": number,
            "text": text,
        }
        for number, text in enumerate(source_lines, 1)
    ]
    agent_d, store_d, thread_d = _make_store_and_thread(tmp_path / "diff-case")
    diff_display: dict[str, object] = {
        "kind": "diff",
        "path": "synthetic/protocol_diff.py",
        "lines_added": len(special_samples),
        "lines_removed": 0,
        "lines": diff_lines,
    }
    diff_event = _build_finished_write_event(agent_d, thread_d, diff_display)
    diff_result = _structured_tool_progress(diff_event, "edit_file", "synthetic/protocol_diff.py")
    assert diff_result["display"] == _baseline_e137abcac_display(diff_event, diff_display)
    diff_rows = _read_archived_rows(store_d, diff_result["display_archive_ref"])
    assert diff_rows == _baseline_e137abcac_safe_rows(diff_event, diff_display)
    assert [row["text"] for row in diff_result["display"]["lines"][1:5]] == ["", "", "", ""]
    assert diff_rows[2:6] == [
        {"kind": "add", "text": "2 +"},
        {"kind": "add", "text": "3 +     <ns:tag>alpha"},
        {"kind": "add", "text": '4 +     <tag_with_underscore id="1">beta'},
        {"kind": "add", "text": "5 +     【逐条结论|结论项"},
    ]
    assert diff_rows[182:186] == [
        {"kind": "add", "text": "182 +"},
        {"kind": "add", "text": "183 +     <ns:tag>omega"},
        {"kind": "add", "text": '184 +     <tag_with_underscore id="2">delta'},
        {"kind": "add", "text": "185 +     【逐条结论|尾部结论项"},
    ]

    # 3. patch 预览与归档（同时覆盖前 20 个预览子文件与第 21 个溢出子文件，且子文件内均含前 180 行与 181+ 行标签行）逐字等于 e137abcac
    patch_files: list[dict[str, object]] = [
        {
            "kind": "diff",
            "path": f"synthetic/pkg/file_{idx:02d}.py",
            "lines_added": len(special_samples),
            "lines_removed": 0,
            "lines": diff_lines if idx in (0, 20) else diff_lines[:6],
        }
        for idx in range(21)
    ]
    agent_p, store_p, thread_p = _make_store_and_thread(tmp_path / "patch-case")
    patch_display: dict[str, object] = {
        "kind": "patch",
        "files": patch_files,
    }
    patch_event = _build_finished_write_event(agent_p, thread_p, patch_display)
    patch_result = _structured_tool_progress(patch_event, "apply_patch", "synthetic/pkg")
    assert patch_result["display"] == _baseline_e137abcac_display(patch_event, patch_display)
    patch_rows = _read_archived_rows(store_p, patch_result["display_archive_ref"])
    assert patch_rows == _baseline_e137abcac_safe_rows(patch_event, patch_display)
    assert len(patch_result["display"]["files"]) == 20
    assert patch_result["display"]["hidden_files"] == 1
    assert [row["text"] for row in patch_result["display"]["files"][0]["lines"][1:5]] == [
        "",
        "",
        "",
        "",
    ]
    assert patch_rows[2:6] == diff_rows[2:6]
    assert patch_rows[182:186] == diff_rows[182:186]
    tail_file_offset = len(patch_rows) - len(diff_rows)
    assert patch_rows[tail_file_offset] == {"kind": "header", "text": "synthetic/pkg/file_20.py"}
    assert patch_rows[tail_file_offset + 2 : tail_file_offset + 6] == diff_rows[2:6]
    assert patch_rows[tail_file_offset + 182 : tail_file_offset + 186] == diff_rows[182:186]
