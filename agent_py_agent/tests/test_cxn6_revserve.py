"""验证停服导回、部署链接、调度目录重建和同一项目搬迁后的服务行为。"""

import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.conversation import task_promotion
from agent_py_agent.agent.conversation.display_archive import (
    archive_display_rows,
    read_display_archive_page,
)
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.user_space import storage_control
from agent_py_agent.agent.user_space.fr_export_old import FrozenReaders
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.user_space.run_workspace import (
    EnsureRunWorkspaceRequest,
    FinishRunWorkspaceRequest,
    ensure_run_workspace,
    finish_run_workspace,
)
from agent_py_agent.cli.resume_loop import _load_task_facts
from agent_py_agent.tests import test_storage_wiring as wiring
from agent_py_agent.tests.test_fr_monitor_run_pack import R1208, _page, _store
from agent_py_agent.tests.test_scheduler_service import _create
from agent_py_agent.tests.test_storage_enabled import _finish, _seed

KEPT_VIEW = False


_RELEASES = ("1626f8f7b1a8c9c43f34fed8631aae9dfa36d4f8", R1208)

_READ_BACK = """
import json, sys
from pathlib import Path
from types import SimpleNamespace
from agent_py_agent.agent.conversation import display_archive as old
from agent_py_agent.cli import resume_loop

assert Path(old.__file__).resolve().is_relative_to(Path.cwd())
assert Path(resume_loop.__file__).resolve().is_relative_to(Path.cwd())
results = {}
for channel, root, ref, task_root in json.load(sys.stdin):
    store = SimpleNamespace(storage=SimpleNamespace(root=Path(root)))
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=Path(root).parent))
    facts = resume_loop._load_task_facts(agent, task_root)
    results[channel] = {"task": facts and facts["task_id"]}
    try:
        page = old.read_display_archive_page(store, ref, 1)
    except old.DisplayArchiveError as exc:
        results[channel]["page"] = exc.code
    else:
        results[channel]["page"] = "".join(row["text"] for row in page["rows"])
print(json.dumps(results))
"""


@pytest.fixture(scope="module")
def old_reads(tmp_path_factory):
    from contextlib import redirect_stdout
    from io import StringIO

    with pytest.MonkeyPatch.context() as patch, redirect_stdout(StringIO()) as output:
        records = _handoff(tmp_path_factory.mktemp("handoff"), patch, output)
    seen = {}
    with FrozenReaders() as readers:
        for release in _RELEASES:
            tree, env = readers._tree(release)
            proc = subprocess.run([sys.executable, "-B", "-c", _READ_BACK], cwd=tree, env=env,
                                  input=json.dumps(records), text=True, capture_output=True, check=True, timeout=90)
            seen[release[:9]] = json.loads(proc.stdout)
    return seen


def _activated_owners(tmp_path, monkeypatch, *, activate=True):
    # 只借用安装身份、停服和进程盘点替身。启用真实迁移域，两个会话共用一次全户交接。
    domains = storage_control.ENABLED
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    monkeypatch.setattr(storage_control, "ENABLED", domains)
    home = ensure_my_agent_home(ctx.home)
    owners = {"local": OwnerIdentity.local_main(), "feishu": OwnerIdentity.provider_user("feishu", "ou_monitor")}
    paths = {name: home_paths_with_owner(home, ensure_owner_home(ctx.home, who)) for name, who in owners.items()}
    for owner in paths.values():
        _seed(owner.owner_home_dir)
    if activate:
        _finish(ctx.runner)
    return paths, owners


def _first_run(owner, channel, identity, key):
    store, thread = _store(owner, channel, identity)
    params = RunParams(source="gateway", request_id=key, run_id=key, task_id=key,
                       root_user_prompt="整理来信", task_attributes={"conversation_thread_id": thread})
    agent = SimpleNamespace(conversation_store=store, home_paths=owner, config=SimpleNamespace(),
                            root=owner.owner_home_dir / "workspace", _current_run_params=params,
                            subagent_run_ids_for_request=lambda task_id: ())
    link = task_promotion.promote_conversation_task_for_run(agent, params)
    return agent, params, link, store, thread


def _handoff(tmp_path, monkeypatch, output):
    paths, owners = _activated_owners(tmp_path, monkeypatch)
    records = []
    for channel, owner in paths.items():
        key = f"read-{channel}"
        agent, _, link, store, thread = _first_run(owner, channel, owners[channel], key)
        assert link.task_path and _load_task_facts(agent, link.task_path)["task_id"] == key
        ref = archive_display_rows(agent, thread_id=thread, rows=[{"text": "文" * 12000 + channel}])
        assert read_display_archive_page(store, ref, 1)["rows"][0]["text"] == channel
        records.append((channel, str(store.storage.root), ref, link.task_path))
    result = wiring.main(["storage", "export-back", "--all", "--json"])
    receipt = json.loads(output.getvalue().splitlines()[-1])
    assert result == 0 and (receipt["step"], receipt["reason"]) == ("handoff", "ok"), receipt
    with storage_control.snapshot(paths["local"].root) as db:
        assert storage_control.read(db, "handoff")["owners"] == 2
    return records


def test_handoff_keeps_display_pages_readable(old_reads):
    seen = {release: [row["page"] for row in data.values()] for release, data in old_reads.items()}
    assert seen == {r[:9]: ["local", "feishu"] for r in _RELEASES}


def test_handoff_keeps_first_workspace_resumable(old_reads):
    seen = {release: [row["task"] for row in data.values()] for release, data in old_reads.items()}
    assert seen == {r[:9]: ["read-local", "read-feishu"] for r in _RELEASES}


def test_handoff_restores_packed_cards_once(tmp_path, monkeypatch):
    from agent_py_agent.agent.common import nofollow_fs
    from agent_py_agent.agent.user_space import storage_handoff as batch
    from agent_py_agent.agent.user_space.run_workspace import _task_card_text
    from agent_py_agent.tests.test_storage_export_capacity import _space

    paths, owners = _activated_owners(tmp_path, monkeypatch)
    cards = []
    expected = []
    for channel, owner in paths.items():
        key = f"packed-{channel}"
        agent, params, link, _, _ = _first_run(owner, channel, owners[channel], key)
        root = Path(link.task_path)
        assert task_promotion.complete_current_conversation_task(
            agent, params.task_attributes, source="gateway", current_task_id=key)
        assert finish_run_workspace(FinishRunWorkspaceRequest(root=root, request_id=key, task_id=key, run_id=key))
        assert not (root / "work/task.yaml").exists()
        ws = json.loads((root / "work/run_workspace.json").read_text())
        expected.append(len(_task_card_text(ws).encode()))
        assert _page(SimpleNamespace(home=owner))["packed_runs"] == 1 and not root.exists()
        cards.append((root / "work/task.yaml", key))

    with monkeypatch.context() as patch:
        patch.setattr(batch, "_capacity_statvfs", lambda root: _space(unit=1))
        devices = {card.parents[2]: i for i, (card, _) in enumerate(cards, 1)}
        patch.setattr(batch, "_capacity_device", lambda root: devices.get(root, 0))
        plan = batch.export_capacity_plan((paths["local"].root,), pending=False)

    # 第一户落盘后打断本次交接。重入应只补另一户，保留已发表的卡片。
    command = ["storage", "export-back", "--all"]
    write = nofollow_fs.write_chunks_atomic_beneath

    def interrupt(owner, parts, chunks, **options):
        write(owner, parts, chunks, **options)
        if parts[-1] == "task.yaml":
            raise InterruptedError("第一张任务卡已发表")

    with monkeypatch.context() as patch:
        patch.setattr(nofollow_fs, "write_chunks_atomic_beneath", interrupt)
        assert wiring.main(command) == 1
    existing, = [card for card, _ in cards if card.exists()]
    before = existing.stat()
    assert wiring.main(command) == 0
    assert existing.stat().st_ino == before.st_ino
    for card, key in cards:
        assert card.is_file() and f'task_id: "{key}"' in card.read_text()
    stamps = [card.stat().st_ino for card, _ in cards]
    assert wiring.main(command) == 0
    assert [card.stat().st_ino for card, _ in cards] == stamps
    for i, (card, _) in enumerate(cards, 1):
        # 目录和成员先按原包计，补出的任务卡也落在同一日目录所在设备。
        assert card.stat().st_size == expected[i - 1]
        outputs = [card.parent.parent, card.parent, *card.parent.iterdir()]
        total = sum(path.stat().st_size if path.is_file() else 1 for path in outputs)
        disk = plan.disks[i]
        assert (disk.output_files, disk.output_bytes) == (len(outputs), total)


@pytest.mark.parametrize("channel", ["local", "feishu"])
@pytest.mark.parametrize("layout", ["data", "parent", "nested"])
def test_resume_through_linked_data_root(tmp_path, channel, layout):
    actual = tmp_path.resolve() / "disk"
    actual.mkdir()
    entry = tmp_path / ("owners/local/data" if layout == "nested" else "data")
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.symlink_to(actual, target_is_directory=True)
    base = ensure_my_agent_home(entry)
    who = OwnerIdentity.local_main() if channel == "local" else OwnerIdentity.provider_user("feishu", "ou_monitor")
    home = home_paths_with_owner(base, ensure_owner_home(base.root, who))
    agent = SimpleNamespace(home_paths=home)
    paths = ensure_run_workspace(EnsureRunWorkspaceRequest(
        home=home.owner_home_dir, template="runs/{date}/letter", task_name="来信", user_prompt="整理来信",
        task_id="letter", run_id="run-letter", request_id="request-letter",
        owner_id=home.owner_id, owner_home=str(home.owner_home_dir),
    ))
    alias = entry / paths.root.relative_to(actual)
    if layout == "parent":
        people = tmp_path / "people"
        people.symlink_to(home.owner_home_dir.parent, target_is_directory=True)
        alias = people / paths.root.relative_to(home.owner_home_dir.parent)
    if not alias.samefile(paths.root) or _load_task_facts(agent, str(paths.root))["task_id"] != "letter":
        pytest.fail("原目录未就绪")
    inner = alias.with_name("inside")
    inner.symlink_to(paths.root, target_is_directory=True)
    assert _load_task_facts(agent, str(inner)) is None
    assert _load_task_facts(agent, str(alias / ".." / alias.name)) is None
    facts = _load_task_facts(agent, str(alias))
    assert facts and facts["task_id"] == "letter"
    assert _load_task_facts(agent, str(alias / "work")) == facts


@pytest.mark.parametrize("channel", ["local", "feishu"])
@pytest.mark.parametrize("mode", ["direct", "indexed", "writer"])
def test_new_monitor_runs_after_scheduler_directory_disappears(tmp_path, channel, mode):
    from agent_py_agent.agent.local_storage.owner_read_index import OwnerReadIndex
    from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
    from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaEnforcer

    base = ensure_my_agent_home(tmp_path.resolve() / "home")
    who = OwnerIdentity.local_main() if channel == "local" else OwnerIdentity.provider_user("feishu", "ou_monitor")
    home = home_paths_with_owner(base, ensure_owner_home(base.root, who))
    store, thread = _store(home, channel, who)
    root = home.owner_home_dir / "data" / "scheduler"

    def open_service():
        options = {}
        if mode != "direct":
            options = dict(quota_enforcer=OwnerQuotaEnforcer(home.owner_home_dir, max_bytes=0),
                           due_index=SchedulerDueIndex(home.global_index_dir / "scheduler_due.sqlite3"),
                           due_owner_id=home.owner_home_dir.name)
        repo = SchedulerRepository(root, owner_provider=home.owner_provider, owner_kind=home.owner_kind,
                                   owner_id=home.owner_id, conversation_store=store, **options)
        return SchedulerService(repo, conversation_store=store, monitor_jitter_window_seconds=0)

    def publish(service, now=1010):
        for _ in range(16):
            service.prepare_tick_slice(now=now, deadline=time.monotonic() + 1, limit=16, direct_history=True)
            if store.wakes.pending():
                break
        return [wake.metadata["scheduler_job_id"] for wake in store.wakes.pending()]

    service = open_service()
    _create(service.repository, thread, name="first")
    service.enqueue_ready_runs(now=1000)
    signal, = store.wakes.pending()
    claim = service.claim_wake(signal, lease_seconds=60, now=1001).claim
    service.finish(claim, status="done", response="完成", delivery_status="sent", now=1002)
    store.wakes.mark_handled(signal.wake_signal_id, now=1003)
    if not service.repository.history_path.is_file() or store.wakes.pending():
        pytest.fail("上一监控未结清")
    if mode == "indexed":
        index = OwnerReadIndex(home.owner_home_dir, owner_id=home.owner_id)
        view = index.advance("scheduler", ("data", "scheduler", "history.jsonl"))
        assert view["status"] == "complete" and view["reason"] == "covered"

    root.rename(tmp_path / "old")
    service.prepare_tick_slice(now=1004, deadline=time.monotonic() + 1, limit=16, direct_history=True)
    writer = open_service() if mode == "writer" else service
    second = _create(writer.repository, thread, name="second")
    published = publish(service)
    # 原地重开同一份账本作对照，不能补写旧历史或重新创建任务。
    if not published and publish(open_service()) != [second["job_id"]]:
        pytest.fail("重开后同一到期记录也未发出")
    assert published == [second["job_id"]]
    signal, = store.wakes.pending()
    # 机器忙时提醒先发出、这一轮还没跟它绑上，线上由下一拍补绑再领；这里也照样多走几拍。
    for _ in range(16):
        if (claim := service.claim_wake(signal, lease_seconds=60, now=1011).claim) is not None:
            break
        service.prepare_tick_slice(now=1011, deadline=time.monotonic() + 1, limit=16, direct_history=True)
    assert claim is not None
    service.finish(claim, status="done", response="完成", delivery_status="sent", now=1012)
    store.wakes.mark_handled(signal.wake_signal_id, now=1013)

    # 仅移走历史时，旧账中已排队的运行仍须等原来的终态核验。
    third = _create(service.repository, thread, name="third")
    service.repository.reserve_due_runs(now=1014)
    history = service.repository.history_path
    saved = history.rename(tmp_path / "saved-history")
    assert not publish(service, 1015)
    saved.rename(history)
    assert publish(service, 1016) == [third["job_id"]]

    # 反过来仅缺账本时，建账不得覆盖已结清运行的原始历史。
    inode, entries = history.stat().st_ino, history.read_bytes()
    service.repository.store_path.rename(tmp_path / "saved-store")
    _create(service.repository, thread, name="fourth")
    assert entries and (history.stat().st_ino, history.read_bytes()) == (inode, entries)


@pytest.fixture
def project_gateway(tmp_path):
    from dataclasses import replace

    from agent_py_agent.agent.gateway_parts import (
        GatewayAskParams,
        _process_gateway_requests,
        read_json_file,
        submit_gateway_ask,
    )
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.workspace_scope import GATEWAY_WORKSPACE_RECEIPT_KEY
    from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent
    from agent_py_agent.cli.gateway_process import _build_gateway_auth_middleware
    from agent_py_agent.tests.test_steer_delivery_recovery import _free_port, _gateway_agent

    agent, paths = _gateway_agent(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    roots = [project]
    port = _free_port()
    client = GatewayChatClientAgent(SimpleNamespace(), replace(agent.config, gateway_port=port),
                                    project, roots, agent.home_paths)
    server = GatewayHTTPServer(port, paths, params=GatewayHTTPServerParams(
        agent=agent, auth_middleware=_build_gateway_auth_middleware(agent.config)))

    def ask(session, prompt, *, before_process=None):
        params = GatewayAskParams(prompt=prompt, chat_session_id=session, save=False,
                                  workspace_root=str(project), workspace_roots=list(map(str, roots)))
        _, queued, response = submit_gateway_ask(
            paths, params=params, submit_request=lambda body: client.post_gateway_json("/ask", body, timeout=5))
        ref = read_json_file(queued)[GATEWAY_WORKSPACE_RECEIPT_KEY]["workspace_ref"]
        if before_process is not None:
            before_process(paths, queued)
        _process_gateway_requests(agent, paths)
        return ref["root_identities"], read_json_file(response)

    server.start()
    try:
        yield agent, project, client, ask
    finally:
        server.stop()


@pytest.mark.parametrize("extra_root", [False, True])
def test_tui_next_turn_after_project_move(tmp_path, project_gateway, extra_root):
    agent, project, client, ask = project_gateway
    roots = client.workspace_roots
    moved = tmp_path / "moved"
    if extra_root:
        second_root, unrelated = tmp_path / "assets", tmp_path / "unrelated"
        second_root.mkdir()
        unrelated.mkdir()
        roots.append(second_root)
    before, first = ask("original", "检查项目")
    original, = agent.conversation_store.threads.list()
    project.rename(moved)
    project.symlink_to(moved, target_is_directory=True)
    if extra_root:
        assets = second_root.rename(tmp_path / "moved-assets")
        second_root.symlink_to(unrelated, target_is_directory=True)
        changed, refused = ask("original", "检查附加目录")
        assert changed != before and refused["error_code"] == "GATEWAY_WORKSPACE_INVALID"
        assert agent.conversation_store.threads.require(original.thread_id).cwd == original.cwd
        second_root.unlink()
        second_root.symlink_to(assets, target_is_directory=True)
    after, second = ask("original", "接着检查")
    continued, = agent.conversation_store.threads.list()
    comparison, other = ask("fresh", "检查新位置")
    if not first["ok"] or not other["ok"] or before != after or before != comparison:
        pytest.fail("对照会话未成功或目录身份已变")
    assert second["ok"], (second.get("error_code"), second.get("error"))
    assert continued.thread_id == original.thread_id and continued.cwd == str(moved)
    assert continued.runtime_workspace_roots == tuple(str(root.resolve()) for root in roots)


def test_explicit_thread_only_follows_a_new_acceptance(tmp_path, project_gateway):
    from agent_py_agent.agent.gateway_parts.request_context import (
        GatewayConversationLoadRequest,
        _load_gateway_thread,
    )
    from agent_py_agent.agent.gateway_parts.workspace_scope import (
        GATEWAY_WORKSPACE_RECEIPT_KEY,
        GatewayWorkspaceScopeError,
        prepare_gateway_workspace_receipt,
    )

    agent, project, _, ask = project_gateway
    _, first = ask("explicit", "检查项目")
    assert first["ok"]
    store = agent.conversation_store
    original, = store.threads.list()
    moved = project.rename(tmp_path / "moved")
    project.symlink_to(moved, target_is_directory=True)
    spec = {"thread_id": original.thread_id}
    request = {"owner_id": original.owner_id, "conversation": spec, "workspace": {"cwd": str(project)}}
    request[GATEWAY_WORKSPACE_RECEIPT_KEY] = prepare_gateway_workspace_receipt(agent, request)

    def load(payload):
        inputs = GatewayConversationLoadRequest(agent, payload, "explicit-next", "接着检查")
        return _load_gateway_thread(inputs, store, spec)

    with pytest.raises(GatewayWorkspaceScopeError):
        load(dict(request, priority="recovery", requeued_at=time.time()))
    assert store.threads.require(original.thread_id) == original
    continued, error = load(request)
    assert error is None and continued.thread_id == original.thread_id
    assert (continued.cwd, continued.runtime_workspace_roots) == (str(moved), (str(moved),))


def test_moved_project_keeps_controls_on_the_right_turn(tmp_path, project_gateway, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from agent_py_agent.agent.backends.base import EchoBackend, ModelResponse
    from agent_py_agent.agent.conversation.control_commands import parse_conversation_command
    from agent_py_agent.cli.chat_parts.control_runtime import (
        ChatControlExecution,
        ChatControlState,
        execute_chat_control,
    )

    agent, project, client, ask = project_gateway
    session = "move-and-stop"
    _, first = ask(session, "检查旧位置")
    assert first["ok"]
    original, = agent.conversation_store.threads.list()
    moved = project.rename(tmp_path / "continued")
    project.symlink_to(moved, target_is_directory=True)
    entered, release = Event(), Event()

    def control(raw, message_id, target=None):
        request_id = target["turn_id"] if target else ""
        state = ChatControlState(bool(target), 0, "", 0, session, request_id, expected_execution=target)
        return execute_chat_control(ChatControlExecution(client, True, state, tui_streaming=True),
                                    parse_conversation_command(raw), message_id=message_id)

    # 只替换模型。搬迁后在同一轮生成期间通过真实客户端插话和停止。
    def generate(_backend, prompt, **options):
        entered.set()
        assert release.wait(75)
        return ModelResponse(text="本轮已停止", backend="echo")

    with monkeypatch.context() as provider, ThreadPoolExecutor(max_workers=1) as worker:
        provider.setattr(EchoBackend, "generate", generate)
        active = worker.submit(ask, session, "沿用搬迁后的项目")
        active.add_done_callback(lambda _: entered.set())
        try:
            assert entered.wait(120)
            if active.done():
                pytest.fail(f"插话前请求已结束，错误码 {active.result()[1].get('error_code')}")
            target = client.request_background_notices(session, after=0)["execution_target"]
            steer = control("/btw 小结一下", "move-steer", target)
            stopped = control("/stop", "move-stop", target)
        finally:
            release.set()
        _, interrupted = active.result(timeout=75)
    assert interrupted["status"] == "interrupted", interrupted.get("error_code")
    assert steer.ok and steer.guidance_dedupe_key and stopped.ok
    assert steer.request_id == interrupted["id"] == target["turn_id"]
    assert not client.request_background_notices(session, after=0).get("execution_target")
    reset = control("/new", "move-new")
    assert reset.ok and reset.details["predecessor_thread_id"] == original.thread_id
    _, result = ask(session, "检查下一轮")
    assert result["ok"] and result["id"] != steer.request_id
    current = agent.conversation_store.threads.resolve(
        channel="chat", channel_user_id="local-agent", channel_conversation_id=session)
    assert current.thread_id == reset.details["thread_id"] != original.thread_id
    assert current.cwd == str(moved) and current.last_user_request_id == result["id"]


@pytest.mark.parametrize("leftover", ["interrupted", "notes"])
def test_handoff_preserves_other_entries_between_runs(tmp_path, monkeypatch, leftover):
    from agent_py_agent.agent.user_space.run_workspace import first_run_root

    paths, owners = _activated_owners(tmp_path, monkeypatch)
    cards = _missing_cards(paths, owners)
    owner = paths["feishu"].owner_home_dir
    when = time.time()
    root = first_run_root(owner, "interrupted", when)
    if leftover == "interrupted":
        # 真实创建入口在第一次 mkdir 后退出，空预约仍归原来的运行所有。
        script = """
import os, sys
from pathlib import Path
from agent_py_agent.agent.user_space.run_workspace import first_run_root, create_run_directory
owner = Path(sys.argv[1])
root = first_run_root(owner, 'interrupted', float(sys.argv[2]))
mkdir = os.mkdir
def stop_before_work(name, *args, **kwargs):
    if name == 'work':
        os._exit(67)
    return mkdir(name, *args, **kwargs)
os.mkdir = stop_before_work
create_run_directory(root, owner=owner, task_id='interrupted', run_id='interrupted')
"""
        process = subprocess.run([sys.executable, "-B", "-c", script, str(owner), str(when)], timeout=90)
        assert process.returncode == 67 and root.is_dir() and not list(root.iterdir())
        entry = root
    else:
        entry = root.parent / "notes.txt"
        entry.write_text("保留")
    before = entry.stat()
    assert wiring.main(["storage", "export-back", "--all", "--json"]) == 0
    assert entry.stat().st_ino == before.st_ino
    assert not list(root.iterdir()) if entry == root else entry.read_text() == "保留"
    assert all(card.is_file() for card in cards)


def _missing_cards(paths, owners):
    cards = []
    for channel, owner in paths.items():
        _, _, link, _, _ = _first_run(owner, channel, owners[channel], f"card-{channel}")
        cards.append(Path(link.task_path) / "work/task.yaml")
    assert not any(card.exists() for card in cards)
    return cards


@pytest.mark.parametrize("n", [1, 10])
def test_handoff_one_stat_per_present_card(tmp_path, monkeypatch, n):
    from agent_py_agent.agent.common import nofollow_fs as fs
    from agent_py_agent.agent.user_space.run_workspace import export_task_cards

    paths, owners = _activated_owners(tmp_path, monkeypatch)
    cards = _missing_cards(paths, owners)
    for channel, owner in paths.items():
        for i in range(1, n):
            _, _, link, _, _ = _first_run(owner, channel, owners[channel], f"count-{i}-{channel}")
            cards.append(Path(link.task_path) / "work/task.yaml")
    checks = []

    def export():
        return sum(export_task_cards(owner.owner_home_dir, lambda: checks.append(1)) for owner in paths.values())

    assert export() == 2 * n and len(checks) == 2  # 每人每天的文件夹核一次，不随卡数增加
    walk, directory = fs._walk_snapshot_chain, fs.open_directory_beneath
    visits = []

    def snapshot(root, parts, expected):
        if parts[-1] == "task.yaml":
            visits.append(parts)
        return walk(root, parts, expected)

    def opened(root, parts, **options):
        if parts and parts[-1] == "work":
            visits.append((*parts, "task.yaml"))
        return directory(root, parts, **options)

    monkeypatch.setattr(fs, "_walk_snapshot_chain", snapshot)
    monkeypatch.setattr(fs, "open_directory_beneath", opened)
    assert export() == 0 and len(checks) == 2
    assert len(visits) == 2 * n
    cards[0].unlink()
    assert export() == 1 and len(checks) == 3 and cards[0].is_file()
    cards[0].write_bytes(b"")  # 上次导回还没落盘就断了电
    assert export() == 1 and len(checks) == 4 and cards[0].stat().st_size
    cards[1].unlink()
    cards[1].symlink_to(cards[0])
    with pytest.raises(fs.NoFollowPathError):
        export()
    assert cards[1].is_symlink() and len(checks) == 4


@pytest.mark.parametrize("point", ["running", "stopped", "unraised"])
def test_cards_are_budgeted_on_their_device_before_handoff(tmp_path, monkeypatch, capsys, point):
    from agent_py_agent.agent.user_space import storage_handoff as batch
    from agent_py_agent.tests.test_storage_export_capacity import _space

    paths, owners = _activated_owners(tmp_path, monkeypatch, activate=point != "unraised")
    cards = _missing_cards(paths, owners)
    probes = []

    def statvfs(root):
        probes.append(root)
        small = point == "running" or point == "stopped" and len(probes) > 1
        return _space(files=1027 if small else 2000000)

    monkeypatch.setattr(batch, "_capacity_statvfs", statvfs)
    monkeypatch.setattr(batch, "_count_loose", lambda *_args: None)  # 这里只看任务卡
    rc = wiring.main(["storage", "export-back", "--all", "--json"])
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    if point == "unraised":
        assert rc == 0 and all(card.is_file() for card in cards)
        assert rows[-1]["reason"] == "ok" and rows[-1]["task_cards"] == 2
        assert len(probes) == 2
    else:
        assert rc == 1 and rows[-1]["code"] == "capacity_insufficient", rows
        assert "1029" in rows[-1]["message"] and "1027" in rows[-1]["message"]
        assert any(row["step"] == "fast_stop" for row in rows) == (point == "stopped")
        assert all(not card.exists() for card in cards)
        assert not storage_control.pending(paths["local"].root)


def test_card_bytes_only_charge_the_workspace_mount(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import storage_handoff as batch
    from agent_py_agent.agent.user_space.run_workspace import _task_card_text
    from agent_py_agent.tests.test_storage_export_capacity import _space

    paths, owners = _activated_owners(tmp_path, monkeypatch)
    cards = _missing_cards(paths, owners)
    monkeypatch.setattr(batch, "_capacity_statvfs", lambda root: _space(unit=1))
    devices = {card.parent: n for n, card in enumerate(cards, 1)}
    monkeypatch.setattr(batch, "_capacity_device", lambda root: devices.get(root, 0))
    plan = batch.export_capacity_plan((paths["local"].root,), pending=False)
    assert set(plan.disks) == {0, 1, 2}
    for folder, device in devices.items():
        data = json.loads((folder / "run_workspace.json").read_text())
        disk = plan.disks[device]
        assert (disk.output_files, disk.output_bytes) == (1, len(_task_card_text(data).encode()))


@pytest.mark.parametrize("n", [1, 10])
def test_move_reads_the_original_receipt_once(tmp_path, project_gateway, monkeypatch, n):
    from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.agent.user_space import kept_files

    agent, project, _, ask = project_gateway
    paths = gateway_paths(agent)
    sessions = [f"moved-{i}" for i in range(n)]
    previous = set()
    for session in sessions:
        _, first = ask(session, "查看现有项目")
        assert first["ok"]
        previous.add(delivery.gateway_input_receipt_path(paths, first["id"]))
    moved = project.rename(tmp_path / "destination")
    project.symlink_to(moved, target_is_directory=True)
    snapshots, reads = [], []

    def count(original, seen):
        def observe(path, **options):
            if path in previous:
                seen.append(path)
            return original(path, **options)
        return observe

    monkeypatch.setattr(delivery, "read_json_snapshot", count(delivery.read_json_snapshot, snapshots))
    monkeypatch.setattr(kept_files, "read_with_stat", count(kept_files.read_with_stat, reads))
    for session in sessions:
        _, second = ask(session, "检查新地址")
        assert second["ok"], second.get("error_code")
    assert (len(snapshots), len(reads)) == (n, n)
    assert set(snapshots) == set(reads) == previous
    # 新一轮仍要查到链接改指，不能因为刚刚通过而继续沿用旧回执。
    different = tmp_path / "different"
    different.mkdir()
    moved.rename(tmp_path / "archive")
    moved.symlink_to(different, target_is_directory=True)
    _, refused = ask(sessions[0], "重新核对工作区")
    assert refused["error_code"] == "GATEWAY_WORKSPACE_INVALID"


def test_move_recovery_before_first_thread_claim(tmp_path, project_gateway):
    from agent_py_agent.agent.gateway_parts.io import read_json_file
    from agent_py_agent.agent.gateway_parts.recovery import recover_gateway_processing_requests
    from agent_py_agent.agent.gateway_parts.workspace_scope import GATEWAY_WORKSPACE_RECEIPT_KEY

    agent, project, _, ask = project_gateway
    session = "move-restart"
    before, first = ask(session, "先看项目")
    assert first["ok"]
    original, = agent.conversation_store.threads.list()
    moved = project.rename(tmp_path / "after-restart")
    project.symlink_to(moved, target_is_directory=True)
    claimed = []
    script = """
from pathlib import Path
import sys
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
paths = gateway_paths_from_root(Path(sys.argv[1]))
claim = claim_request(paths, paths.inbox / sys.argv[2])
assert claim and claim.request_id == Path(sys.argv[2]).stem
"""

    def restart(paths, queued):
        initial = read_json_file(queued)[GATEWAY_WORKSPACE_RECEIPT_KEY]
        assert initial["workspace_path"] == str(moved)
        subprocess.run([sys.executable, "-B", "-c", script, str(paths.root), queued.name], check=True, timeout=90)
        record = read_json_file(paths.processing / queued.name)
        assert not (record.keys() & {"conversation_claim", "runtime_authority"})
        claimed.append(record["id"])
        result = recover_gateway_processing_requests(paths, startup=True, planned_restart=True, agent=agent,
                                                     max_attempts=2, timeout_seconds=900)
        assert result["requeued"] == 1
        requeued = read_json_file(queued)
        assert requeued["active_turn_recovery"]["dead_execution_attempt_id"] == record["execution_attempt_id"]
        assert requeued[GATEWAY_WORKSPACE_RECEIPT_KEY] == initial

    after, response = ask(session, "重启后接着看", before_process=restart)
    assert before == after and claimed == [response["id"]]
    assert response["ok"], response.get("error_code")
    current, = agent.conversation_store.threads.list()
    assert current.thread_id == original.thread_id and current.cwd == str(moved)
    assert current.last_user_request_id == response["id"]


@pytest.mark.parametrize("move_first", [False, True])
def test_new_session_follows_its_inherited_project(tmp_path, project_gateway, move_first):
    from agent_py_agent.agent.conversation.control_commands import parse_conversation_command
    from agent_py_agent.cli.chat_parts.control_runtime import (
        ChatControlExecution,
        ChatControlState,
        execute_chat_control,
    )

    agent, project, client, ask = project_gateway
    session = "move-and-new"
    before, first = ask(session, "检查原项目")
    assert first["ok"]
    threads = agent.conversation_store.threads
    original, = threads.list()
    moved = tmp_path / "new-address"

    def move():
        project.rename(moved)
        project.symlink_to(moved, target_is_directory=True)

    if move_first:
        move()
    reset = execute_chat_control(
        ChatControlExecution(client, True, ChatControlState(False, 0, "", 0, session), tui_streaming=True),
        parse_conversation_command("/new"), message_id="new-near-move")
    assert reset.ok and reset.details["predecessor_thread_id"] == original.thread_id
    successor = threads.require(reset.details["thread_id"])
    assert not successor.last_user_request_id and successor.cwd == original.cwd
    if not move_first:
        move()

    unrelated = tmp_path / "another-project"
    unrelated.mkdir()
    project.unlink()
    project.symlink_to(unrelated, target_is_directory=True)
    changed, refused = ask(session, "确认当前项目")
    assert changed != before and refused["error_code"] == "GATEWAY_WORKSPACE_INVALID"
    assert threads.require(successor.thread_id).cwd == original.cwd
    project.unlink()
    project.symlink_to(moved, target_is_directory=True)

    answers = [ask(session, question) for question in ("检查新位置", "继续同一项目")]
    assert all(identity == before for identity, _ in answers)
    assert all(reply["ok"] for _, reply in answers), [reply.get("error_code") for _, reply in answers]
    current = threads.resolve(channel="chat", channel_user_id="local-agent", channel_conversation_id=session)
    assert current.thread_id == successor.thread_id and current.cwd == str(moved)
    assert current.last_user_request_id == answers[-1][1]["id"]
    assert threads.require(original.thread_id).cwd == original.cwd


def test_gateway_checks_existing_roots_before_binding(tmp_path, project_gateway, monkeypatch):
    agent, project, client, ask = project_gateway
    session = "additional-root"
    _, first = ask(session, "核对项目")
    assert first["ok"]
    threads = agent.conversation_store.threads
    original, = threads.list()
    attempted = []
    bind = threads._bind_existing

    def observe(thread_id, request, **options):
        attempted.append(thread_id)
        return bind(thread_id, request, **options)

    monkeypatch.setattr(threads, "_bind_existing", observe)
    extra = tmp_path / "extra"
    extra.mkdir()
    client.workspace_roots.append(extra)
    _, refused = ask(session, "核对新根目录")
    assert refused["error_code"] == "GATEWAY_WORKSPACE_INVALID"
    assert not attempted
    assert threads.require(original.thread_id) == original
    client.workspace_roots.pop()
    moved = project.rename(tmp_path / "continued")
    project.symlink_to(moved, target_is_directory=True)
    _, continued = ask(session, "沿用原项目")
    assert continued["ok"] and attempted[0] == original.thread_id
    assert threads.require(original.thread_id).cwd == str(moved)
