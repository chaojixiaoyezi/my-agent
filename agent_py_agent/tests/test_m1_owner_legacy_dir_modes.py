"""旧 owner 目录：容量写方收紧，IM/本机 status 仍只读；重启探测单独走完整性门。"""

import os
import stat
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.probe_attestation import ProbeProfile, begin_probe
from agent_py_agent.agent.conversation.im_task_status import _unsupervised_capacity_residual
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests.test_rf_w8_owner_capacity_unsupervised import (
    _age_index,
    _observed_for,
    _occupancy,
    _residual,
    _status_coverage,
    _sweep,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX 目录权限合同")


@pytest.fixture(params=(OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_example")),
                ids=("local-main", "feishu-user"))
def owner(tmp_path, request):
    return ensure_owner_home(tmp_path / ".my-agent", request.param)


def _mode(path):
    return stat.S_IMODE(path.lstat().st_mode)


@pytest.mark.parametrize("mode", [0o700, 0o755, 0o775, 0o757], ids=oct)
def test_probe_epoch_uses_private_file_in_nonwritable_owner_directory(owner, mode):
    profile = ProbeProfile(owner.root, owner.home_dir.relative_to(owner.root).parts, "example", ("v1", "v1"))
    private = owner.data_dir / "private_interactions"
    owner.data_dir.chmod(0o755)
    private.chmod(mode)
    transport = object()
    backend = SimpleNamespace(_probe_profile=profile, _builtin_probe_transport=transport, api_key="synthetic")
    key = ("example", "local", "model", False, transport)
    scope = SimpleNamespace(owner_home=owner.home_dir)

    def sign(*args):
        pytest.fail("本用例只建立代次，不签名或联系模型")

    ticket = begin_probe(backend, key, scope, sign)
    epoch = owner.root.joinpath(*profile.epoch)
    if mode in (0o700, 0o755):
        assert ticket is not None and _mode(epoch) == 0o600
        assert begin_probe(backend, key, scope, sign).epoch == ticket.epoch
    else:
        assert ticket is None and not epoch.exists()
    assert _mode(private) == mode and _mode(owner.data_dir) == 0o755


@pytest.mark.parametrize("mode", [0o700, 0o755, 0o775, 0o757], ids=oct)
def test_capacity_owner_writer_restores_both_status_views(owner, tmp_path, monkeypatch, mode):
    project = tmp_path / "project"
    project.mkdir()
    workspace = owner.workspace_dir / "runtime" / "workspaces" / project.name / "subagents"
    def launch():
        return SubAgentManager(workspace, workspace_root=project, owner_id=owner.owner_id,
                               owner_home_dir=str(owner.home_dir), owner_scope_root=str(owner.home_dir),
                               execution_mode="local_unmanaged")

    manager = launch()
    home = SimpleNamespace(owner_workspace_dir=owner.workspace_dir)
    run = manager.create_run(goal="未结清的合成占用", root_id="root", parent_id="root")
    _age_index(manager)
    _observed_for(monkeypatch, manager)
    _sweep(manager)
    assert _residual(manager)["active_runs"] == 1
    assert _unsupervised_capacity_residual(home) == 1
    directory = oc.owner_capacity_dir(manager)
    database = directory / "capacity.sqlite3"
    directory.chmod(mode)
    before = directory.lstat(), database.lstat(), directory.parent.lstat()
    if mode != 0o700:
        assert _unsupervised_capacity_residual(home) == 0
        assert _status_coverage(manager)["capacity_residual_unsupervised"]["status"] == "unavailable"
        assert _mode(directory) == mode, "只读状态不负责迁移"

    manager = launch()
    im_count = _unsupervised_capacity_residual(home)
    cli = _status_coverage(manager)["capacity_residual_unsupervised"]
    if mode in (0o700, 0o755):
        assert (im_count, cli.get("active_runs")) == (1, 1)
        assert cli["run_ids"] == [f"project/{run.id}"] and _mode(directory) == 0o700
    else:
        assert im_count == 0 and cli["status"] == "unavailable"
        assert _mode(directory) == mode, "不可把他人可写的目录修成可信"
    assert _occupancy(manager, run.id) == (1, None)
    assert _mode(database) == 0o600 and _mode(directory.parent) == stat.S_IMODE(before[2].st_mode)
    assert os.path.samestat(directory.lstat(), before[0]) and os.path.samestat(database.lstat(), before[1])


@pytest.mark.parametrize("condition", ["unbound", "writable_service_parent", "public_database"])
def test_writer_does_not_relabel_unqualified_capacity_storage(owner, tmp_path, condition):
    project = tmp_path / "project"
    project.mkdir()
    workspace = owner.workspace_dir / "runtime" / "workspaces" / project.name / "subagents"
    directory = oc.owner_capacity_dir(SimpleNamespace(owner_home_dir=owner.home_dir))
    directory.mkdir(mode=0o700, parents=True)
    directory.chmod(0o755)
    if condition == "writable_service_parent":
        directory.parent.chmod(0o775)
    if condition == "public_database":
        database = oc._capacity_index(directory).path
        database.chmod(0o644)
    scope = "" if condition == "unbound" else str(owner.home_dir)
    manager = SubAgentManager(workspace, workspace_root=project, owner_id=owner.owner_id,
                              owner_home_dir=str(owner.home_dir), owner_scope_root=scope,
                              execution_mode="local_unmanaged")
    assert _mode(directory) == 0o755
    assert _status_coverage(manager)["capacity_residual_unsupervised"]["status"] == "unavailable"
