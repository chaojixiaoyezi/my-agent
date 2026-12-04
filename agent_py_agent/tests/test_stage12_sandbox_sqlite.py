"""SQLite 瞬时侧车重试须保留独占路径的硬隐私遮罩。"""

import pytest

from agent_py_agent.agent.tooling.sandbox import prune_transient_bwrap_sidecar_mounts


@pytest.mark.parametrize("suffix", ("-wal", "-shm", "-journal"))
def test_failed_hidden_mask_is_never_classified_as_optional_bind(tmp_path, suffix):
    leaf = tmp_path / f"runtime.db{suffix}"
    leaf.write_bytes(b"")
    path = str(leaf)
    optional = ["--ro-bind-try", path, path]
    mask = ["--ro-bind", "/dev/null", path]
    argv = ["bwrap", *optional, *mask, "--", "/bin/true"]
    mask_failure = f"bwrap: Can't bind mount /oldroot/dev/null on /newroot{path}: No such file or directory"
    source_failure = f"bwrap: Can't find source path {path}: No such file or directory"

    assert prune_transient_bwrap_sidecar_mounts(argv, mask_failure) is None
    assert prune_transient_bwrap_sidecar_mounts(argv, source_failure) == ["bwrap", *mask, "--", "/bin/true"]


def test_neighboring_mount_error_does_not_match_sidecar_path():
    path = "/data/runtime.db-wal"
    argv = ["bwrap", "--ro-bind-try", path, path, "--", "/bin/true"]
    different_mount = f"{path}.backup"
    stderr = f"bwrap: Can't bind mount /oldroot{different_mount} on /newroot{different_mount}: Invalid argument"

    assert prune_transient_bwrap_sidecar_mounts(argv, stderr) is None
