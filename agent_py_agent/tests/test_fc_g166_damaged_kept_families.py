"""g166: 老用户升级时单个旧文件损坏的行为验证：
- 内容损坏（半截 JSON / 空文件 / 非 UTF-8）：原样字节迁入 kept_files 并删掉磁盘原件，不报 OLDER_SOURCE_HELD；
- 权限不可读（permission_denied）：留在磁盘原地并记 OLDER_SOURCE_HELD，修好后下次启动接进库；
- 同名目录（is_directory）：忽略并原样留在原地，不影响同批其他文件；
- 任何情况下，同类的好文件及其他用户均正常迁移与读取。
"""
from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES, KeptFileFamily

_LEGACY_MTIME_NS = 1_700_000_000_000_000_000

_FIVE_SAMPLE_FAMILIES: tuple[str, ...] = (
    "gateway_input_receipt",
    "gateway_response",
    "user_conv_thread",
    "user_wake_normal",
    "user_conv_session_task",
)

_OTHER_FOUR_DAMAGE_KINDS: tuple[str, ...] = (
    "empty_file",
    "non_utf8",
    "is_directory",
    "permission_denied",
)

_CONTENT_DAMAGE_KINDS: frozenset[str] = frozenset({"truncated_json", "empty_file", "non_utf8"})

_ALL_FAMILY_NAMES: tuple[str, ...] = tuple(sorted(FAMILIES))


def _scope_roots(tmp_path: Path, family: KeptFileFamily) -> tuple[Path, Path]:
    if family.scope == "gateway":
        root = tmp_path / "gw_primary"
        other = tmp_path / "gw_other"
    else:
        root = tmp_path / "home" / "owners" / "providers" / "feishu" / "users" / "u_primary"
        other = tmp_path / "home" / "owners" / "providers" / "feishu" / "users" / "u_other"
    root.mkdir(parents=True, exist_ok=True)
    other.mkdir(parents=True, exist_ok=True)
    return root, other


def _is_singleton_family(family: KeptFileFamily) -> bool:
    return family.wildcard_count == 0 and not family.filename_suffix.startswith(".")


def _family_path(root: Path, family: KeptFileFamily, stem: str, wildcard_tag: str) -> Path:
    parts = [wildcard_tag if seg == "*" else seg for seg in family.relative_dir]
    filename = f"{stem}{family.filename_suffix}" if family.filename_suffix.startswith(".") else family.filename_suffix
    path = root.joinpath(*parts, filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _valid_bytes(family: KeptFileFamily, label: str) -> bytes:
    if family.filename_suffix == ".chunks.jsonl":
        return (json.dumps({"id": label, "seq": 1, "delta": "ok"}) + "\n").encode("utf-8")
    return json.dumps(
        {"id": label, "state": "consumed", "status": "delivered"},
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")


def _write_legacy(path: Path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    os.utime(path, ns=(_LEGACY_MTIME_NS, _LEGACY_MTIME_NS))


def _held_records_for(caplog: pytest.LogCaptureFixture, target: Path) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if "OLDER_SOURCE_HELD" in record.getMessage() and target.name in record.getMessage()
    ]


def _run_family_damage_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    family_name: str,
    damage_kind: str,
) -> None:
    family = FAMILIES[family_name]
    root, other_root = _scope_roots(tmp_path, family)
    singleton = _is_singleton_family(family)

    good_bytes = _valid_bytes(family, f"good-{family_name}")
    repaired_bytes = _valid_bytes(family, f"repaired-{family_name}")
    other_bytes = _valid_bytes(family, f"other-{family_name}")

    good_path: Path | None
    if singleton:
        good_path = None
        bad_path = _family_path(root, family, "bad", "w1")
    elif not family.filename_suffix.startswith("."):
        good_path = _family_path(root, family, "good", "w_good")
        bad_path = _family_path(root, family, "bad", "w_bad")
    else:
        good_path = _family_path(root, family, "good", "w1")
        bad_path = _family_path(root, family, "bad", "w1")
    other_good_path = _family_path(other_root, family, "other_good", "w1")

    if good_path is not None:
        _write_legacy(good_path, good_bytes)
    _write_legacy(other_good_path, other_bytes)

    bad_bytes_before: bytes | None = None
    blocked = [False]
    real_read_bytes = Path.read_bytes

    if damage_kind == "truncated_json":
        bad_bytes_before = b'{"id": "bad", "broken": '
        _write_legacy(bad_path, bad_bytes_before)
    elif damage_kind == "empty_file":
        bad_bytes_before = b""
        _write_legacy(bad_path, bad_bytes_before)
    elif damage_kind == "non_utf8":
        bad_bytes_before = b"\x80\x81\xfe\xff"
        _write_legacy(bad_path, bad_bytes_before)
    elif damage_kind == "is_directory":
        bad_path.mkdir(parents=True, exist_ok=True)
        (bad_path / "keep.txt").write_bytes(b"dir-untouched")
    elif damage_kind == "permission_denied":
        bad_bytes_before = repaired_bytes
        _write_legacy(bad_path, bad_bytes_before)
        blocked[0] = True

        real_open = os.open

        def guarded_open(path, *args, **options):
            if blocked[0] and isinstance(path, (str, Path)) and Path(path) == bad_path:
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return real_open(path, *args, **options)

        monkeypatch.setattr(os, "open", guarded_open)
    else:
        raise AssertionError(f"unexpected damage_kind: {damage_kind}")

    try:
        with (
            kept_files.writable_process_scope(True),
            caplog.at_level(logging.ERROR, logger="agent_py_agent.agent.user_space.kept_files"),
        ):
            # 坏文件不阻塞本用户/本网关切换，也不影响其他用户/网关。
            kept_files.switch_family(root, family)
            kept_files.switch_family(other_root, family)

            assert not other_good_path.exists()
            assert kept_files.read(other_good_path) == other_bytes

            # 同类的好文件照常搬完且可读。
            if good_path is not None:
                assert not good_path.exists(), f"{family_name}({damage_kind}): 好文件未收走"
                assert kept_files.read(good_path) == good_bytes

            held_logs = _held_records_for(caplog, bad_path)

            if damage_kind in _CONTENT_DAMAGE_KINDS:
                # 内容损坏：原样字节迁入 kept_files，不报 OLDER_SOURCE_HELD，磁盘原件已删。
                assert not held_logs, (
                    f"{family_name}({damage_kind}): 内容损坏不应记 OLDER_SOURCE_HELD: "
                    f"{[r.getMessage() for r in held_logs]}"
                )
                assert kept_files.exists(bad_path), (
                    f"{family_name}({damage_kind}): 内容损坏文件应迁入 kept_files"
                )
                assert kept_files.read(bad_path) == bad_bytes_before, (
                    f"{family_name}({damage_kind}): kept_files 读回字节与原损坏内容不一致"
                )
                assert not bad_path.exists(), (
                    f"{family_name}({damage_kind}): 迁入后磁盘原件未删除"
                )
            elif damage_kind == "is_directory":
                # 同名目录：忽略，原样留在原地，不影响同批其他文件。
                assert not held_logs, (
                    f"{family_name}({damage_kind}): 同名目录不应记 OLDER_SOURCE_HELD"
                )
                assert not kept_files.exists(bad_path), (
                    f"{family_name}({damage_kind}): 同名目录不应导入 kept_files"
                )
                assert bad_path.is_dir(), f"{family_name}({damage_kind}): 同名目录应原样留在原地"
                assert (bad_path / "keep.txt").read_bytes() == b"dir-untouched"

                # 移除目录并换成正常文件后，下一次启动能接进库并收走原件。
                shutil.rmtree(bad_path)
                bad_path.write_bytes(repaired_bytes)
                repaired_ns = time.time_ns() + 1_000_000_000
                os.utime(bad_path, ns=(repaired_ns, repaired_ns))
                kept_files.close_connections(root, scope=family.scope)
                assert kept_files.read(bad_path) == repaired_bytes
                assert not bad_path.exists(), f"{family_name}({damage_kind}): 替换正常文件后原件未收走"
            else:
                # permission_denied：留在磁盘原地并记 OLDER_SOURCE_HELD，修好后下次启动接进库。
                assert held_logs, (
                    f"{family_name}({damage_kind}): 缺少针对 {bad_path.name} 的 OLDER_SOURCE_HELD 日志"
                )
                assert not kept_files.exists(bad_path), (
                    f"{family_name}({damage_kind}): 不可读文件不应导入 kept_files"
                )
                assert bad_path.is_file(), f"{family_name}({damage_kind}): 不可读文件被误删或丢失"
                assert real_read_bytes(bad_path) == bad_bytes_before, (
                    f"{family_name}({damage_kind}): 不可读文件内容被篡改"
                )

                blocked[0] = False
                repaired_ns = time.time_ns() + 1_000_000_000
                os.utime(bad_path, ns=(repaired_ns, repaired_ns))

                kept_files.close_connections(root, scope=family.scope)
                assert kept_files.read(bad_path) == repaired_bytes
                assert not bad_path.exists(), f"{family_name}({damage_kind}): 修好接进库后原件未收走"
    finally:
        kept_files.close_connections(root, scope=family.scope)
        kept_files.close_connections(other_root, scope=family.scope)


def test_families_count_matches_all_57_registered_families() -> None:
    assert len(FAMILIES) == 57


@pytest.mark.parametrize("family_name", _ALL_FAMILY_NAMES)
def test_truncated_json_all_57_families(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    family_name: str,
) -> None:
    _run_family_damage_check(tmp_path, monkeypatch, caplog, family_name, "truncated_json")


@pytest.mark.parametrize("damage_kind", _OTHER_FOUR_DAMAGE_KINDS)
@pytest.mark.parametrize("family_name", _FIVE_SAMPLE_FAMILIES)
def test_other_four_damage_modes_across_five_families(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    family_name: str,
    damage_kind: str,
) -> None:
    _run_family_damage_check(tmp_path, monkeypatch, caplog, family_name, damage_kind)
