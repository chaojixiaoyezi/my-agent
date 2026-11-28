"""单进程启动遇到旧角色或未结执行责任时，原件和相邻业务数据必须保留。"""
import os

import pytest

from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
from agent_py_agent.agent.gateway_parts.standalone_sources import (
    StandaloneSourceUnproven,
    require_standalone_sources,
)


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "directory"])
def test_unsafe_old_role_file_is_refused_without_touching_target(tmp_path, kind):
    paths = gateway_paths_from_root(tmp_path)
    worker_dir = tmp_path / "workers"
    worker_dir.mkdir()
    marker = worker_dir / "w0.json"
    target = tmp_path / "untouched"
    target.write_bytes(b"untouched")
    if kind == "symlink":
        marker.symlink_to(target)
    elif kind == "hardlink":
        os.link(target, marker)
    elif kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("当前平台不支持 FIFO")
        os.mkfifo(marker)
    else:
        marker.mkdir()

    with standalone_lifecycle_guard(tmp_path) as held:
        before = marker.lstat()
        with pytest.raises(StandaloneSourceUnproven):
            require_standalone_sources(paths, held)
        after = marker.lstat()
    assert (after.st_mode, after.st_ino) == (before.st_mode, before.st_ino)
    assert target.read_bytes() == b"untouched"


@pytest.mark.parametrize("state", ["reserved", "abandoned"])
def test_unconfirmed_executor_record_and_business_files_survive_start_refusal(tmp_path, state):
    paths = gateway_paths_from_root(tmp_path)
    record = tmp_path / "workers" / "executors" / "w0" / "original.json"
    record.parent.mkdir(parents=True)
    record.write_bytes(('{"state":"' + state + '","process_identity":null}').encode())
    evidence = [record]
    for relative in ("requests/pending/keep.json", "control_operations/keep.json",
                     "ingress/keep.json", "responses/keep.json"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True)
        path.write_bytes(relative.encode())
        evidence.append(path)

    before = {path: path.read_bytes() for path in evidence}
    with standalone_lifecycle_guard(tmp_path) as held:
        with pytest.raises(StandaloneSourceUnproven) as caught:
            require_standalone_sources(paths, held)
    assert caught.value.error_code == "GATEWAY_STANDALONE_SOURCE_UNPROVEN"
    assert {path: path.read_bytes() for path in evidence} == before
