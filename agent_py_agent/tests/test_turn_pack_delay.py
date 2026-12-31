"""ag21：一天 200 回合（半数调工具）结案后下一轮 owner 维护即打包，消息归档索引合并，未结案回合不动。"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.context_compactor import RuntimeCompactPolicy
from agent_py_agent.agent.conversation import compact_checkpoint as checkpoints
from agent_py_agent.agent.conversation import task_history
from agent_py_agent.agent.conversation.message_scan import cold_message_lookup
from agent_py_agent.agent.conversation.models import (
    TASK_LINK_PACK_ORIGIN,
    ConversationCompactCommit,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.task_promotion import promote_current_conversation_task
from agent_py_agent.agent.memory_archive.artifact.reader import (
    ReadToolOutputArtifactRequest,
    read_tool_output_artifact,
)
from agent_py_agent.agent.memory_archive.compact_context_bundle import load_main_context_bundle_ref
from agent_py_agent.agent.memory_archive.compact_tool_output_refs import (
    tool_call_source_refs,
    tool_output_source_refs,
)
from agent_py_agent.agent.memory_archive.compact_work_state.run_intent_sources import (
    _run_intent_from_task_json_report,
)
from agent_py_agent.agent.memory_archive.runtime_fact_source import (
    RuntimeFactSourceRequest,
    write_runtime_fact_source,
)
from agent_py_agent.agent.memory_archive.tool_output_externalizer import (
    ExternalizeToolOutputRequest,
    externalize_tool_output_record,
)
from agent_py_agent.agent.run_intent import _runtime_fact_payload
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space.context_bundle import (
    MainContextBundleRequest,
    build_main_context_bundle,
    latest_main_context_bundle_path,
)
from agent_py_agent.agent.user_space.context_bundle_artifacts import (
    MainContextBundleArtifactUpdateRequest,
    _read_bundle_report,
    update_main_context_bundle_artifacts,
)
from agent_py_agent.agent.user_space.fr_export_old import FrozenReaders
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.home_runtime_query import (
    TaskWorkspaceQuery,
    find_task_workspace,
    home_task_workspace_payload,
    list_task_workspaces,
)
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.user_space.run_dir_pack import RunFileSource
from agent_py_agent.agent.user_space.run_workspace import (
    EnsureRunWorkspaceRequest,
    ensure_run_workspace,
)
from agent_py_agent.agent.user_space.turn_file_pack import (
    TURN_FILE_PACK_GRACE_SECONDS,
    read_turn_file,
)

TOTAL_TURNS_COUNT = 200
ARCHIVE_INDEX_MAX_FILES_COUNT = 4
RELEASE_1208 = "155d6e71a514093a82a6c9c988487b53176a606f"
CHANNELS = ("local_main", "feishu")
KEPT_VIEW = False  # 几百个回合的打包都由产品自己的入口读回，这里不需要把库里的行当文件看
# 先造一整天 200 个回合再打包，忙的机器上两个版本都要一百多秒，全局 120 秒不够
pytestmark = pytest.mark.timeout(300)

_READ_1208_MESSAGES = """
import json, sys
from pathlib import Path
from agent_py_agent.agent.conversation.message_scan import cold_message_lookup
from agent_py_agent.agent.conversation.store import ConversationStore
conv_root, thread_id, sample_id = json.loads(sys.stdin.read())
store = ConversationStore(Path(conv_root), initialize=False)
rows, errors = store.messages.recent_report(thread_id, limit=0)
assert not errors, errors
looked_up = cold_message_lookup(store.storage.message_path(thread_id), f"id:{sample_id}")
assert looked_up is not None and looked_up[0].message_id == sample_id
print(json.dumps([r.message_id for r in rows]))
"""


def _seed_owner(root: Path, imported_at: float) -> None:
    with RuntimeRepository(root / "runtime.db").transaction() as conn:
        conn.execute("INSERT OR IGNORE INTO metadata VALUES('schema_generation','1')")
    assert raise_storage_generation(root / "runtime.db")

    def decode(key, raw):
        return (state.Row(key, 1, raw),)

    anchor = root / "toy.json"
    anchor.write_bytes(b"{}")
    anchor.chmod(0o600)
    toy = state.Domain(
        "toy",
        1,
        (state.Source("toy.json"),),
        decode,
        lambda key, raw: state.canonical_digest(decode(key, raw)),
        lambda rows: ((r.key, r.value) for r in rows),
        lambda rows: (),
    )
    assert state.activate(root, toy, ready=True).state == "imported"
    # 将启用水位拨回合成日零点之前，保证测试全流程零 sleep 也能精确覆盖本日新建回合。
    with state._owner(root) as owner:
        ticket = state._confirmed_file_row_ticket(owner)
        with state._state(owner, ticket, write=True) as (db, _):
            db.execute("UPDATE meta SET imported_at=?", (imported_at,))
            db.commit()


def _build_owner_env(base_dir: Path, channel: str, imported_at: float) -> SimpleNamespace:
    home = ensure_my_agent_home(base_dir / f"home-{channel}")
    main_root = Path(home.owner_home_dir)
    if channel == "feishu":
        identity = OwnerIdentity.provider_user("feishu", "ou_ag21_synthetic")
        resolved = ensure_owner_home(home.root, identity)
        paths = home_paths_with_owner(home, resolved)
        owner_root = Path(resolved.home_dir)
        _seed_owner(main_root, imported_at)
    else:
        identity = OwnerIdentity.local_main()
        paths = home
        owner_root = main_root
    _seed_owner(owner_root, imported_at)
    workspace = Path(paths.owner_workspace_dir)
    workspace.mkdir(parents=True, exist_ok=True)
    conv_root = workspace / "runtime" / "workspaces" / "main-ag21synthetic" / "conversations"
    store = ConversationStore(conv_root)
    thread = store.threads.get_or_create({
        "owner_id": paths.owner_id,
        "owner_home": str(owner_root),
        "now": imported_at + 1.0,
        "canonical_user_id": identity.owner_id,
        "channel": "tui" if channel == "local_main" else "feishu",
        "channel_conversation_id": "ag21-day",
        "channel_user_id": identity.owner_id,
        "workspace_root": str(workspace),
    })
    return SimpleNamespace(
        channel=channel,
        home=paths,
        root=owner_root,
        workspace=workspace,
        store=store,
        conv_root=conv_root,
        conv_rel=conv_root.relative_to(owner_root).as_posix(),
        thread_id=thread.thread_id,
    )


def _file_stamps(paths: list[Path]) -> dict[Path, tuple[bytes, int, int, int]]:
    out: dict[Path, tuple[bytes, int, int, int]] = {}
    for path in paths:
        info = path.stat()
        out[path] = (
            b"" if path.name.endswith(".lock") else path.read_bytes(),
            info.st_ino,
            info.st_mtime_ns,
            info.st_mode & 0o777,
        )
    return out


def _read_all_turn_snapshots(env: SimpleNamespace, items: list[dict]) -> list[dict]:
    listed_by_task = {
        str(row.get("state", {}).get("task_id") or ""): row
        for row in list_task_workspaces(env.home, TaskWorkspaceQuery(limit=0))
    }
    snapshots: list[dict] = []
    for item in items:
        json_path: Path = item["json_path"]
        md_path: Path = item["md_path"]
        fact_path: Path = item["fact_dir"] / "task.json"
        bundle_file = read_turn_file(json_path)
        md_file = read_turn_file(md_path)
        fact_file = read_turn_file(fact_path)
        assert bundle_file is not None and md_file is not None and fact_file is not None
        snap = {
            "bundle_bytes": bundle_file.data,
            "md_bytes": md_file.data,
            "fact_bytes": fact_file.data,
            "bundle_ref": load_main_context_bundle_ref(env.workspace, str(json_path)),
            "bundle_payload": _read_bundle_report(json_path).payload,
            "fact_payload": _runtime_fact_payload(fact_path),
            "intent": _run_intent_from_task_json_report(fact_path),
        }
        if item["called_tool"]:
            task_id = item["task_id"]
            run_root: Path = item["run_root"]
            link = env.store.tasks.load(task_id)
            assert link is not None and link.status == "completed"
            assert env.store.tasks.contains_task(env.thread_id, task_id)
            listed_row = listed_by_task.get(task_id)
            assert listed_row is not None and listed_row["root"] == str(run_root)
            if item["index"] in (1, 3, 197, 199):
                ws_payload = home_task_workspace_payload(env.home, task_id)
                assert ws_payload is not None and ws_payload["exists"] is True
                snap["found_workspace"] = find_task_workspace(env.home, task_id)
                snap["workspace_payload"] = {
                    key: value
                    for key, value in ws_payload.items()
                    if key not in ("recommended_read_paths", "authority_validation")
                }
            snap["task_link"] = link.to_dict()
            snap["listed_root"] = listed_row["root"]
            snap["state_bytes"] = RunFileSource(run_root / "work" / "state.json").read_bytes()
            snap["identity_bytes"] = RunFileSource(run_root / "work" / "run_workspace.json").read_bytes()
            scope = {
                "conversation_request_id": item["request_id"],
                "request_id": item["request_id"],
                "run_id": item["run_id"],
                "task_id": task_id,
            }
            if item["externalized_ref"]:
                out_refs = tool_output_source_refs(env.root, scope)
                assert any(ref.get("scoped_call_id") == item["externalized_ref"] for ref in out_refs), (
                    item["request_id"], out_refs
                )
                art = read_tool_output_artifact(ReadToolOutputArtifactRequest(
                    root=env.root,
                    artifact_ref=item["externalized_ref"],
                    run_id=item["run_id"],
                    task_id=task_id,
                    request_id=item["request_id"],
                ))
                assert art.get("ok") is True, art
                snap["artifact_content"] = art["content"]
            else:
                call_refs = tool_call_source_refs(env.root, scope)
                assert any(ref.get("call_id") == item["call_id"] for ref in call_refs), (
                    item["request_id"], call_refs
                )
                snap["call_tools"] = [ref["tool"] for ref in call_refs if ref.get("call_id") == item["call_id"]]
        snapshots.append(snap)
    return snapshots


def _count_settled_loose_files(env: SimpleNamespace, settled: list[dict]) -> dict[str, int]:
    bundles_loose = 0
    facts_loose = 0
    runs_loose = 0
    tasks_loose = 0
    members_loose = 0
    thread_path = env.store.storage.thread_path(env.thread_id)
    history_dir = task_history.history_root(thread_path)
    for item in settled:
        for candidate in (
            item["json_path"],
            item["json_path"].with_name(item["json_path"].name + ".lock"),
            item["md_path"],
            item["md_path"].with_name(item["md_path"].name + ".lock"),
        ):
            if candidate.exists():
                bundles_loose += 1
        fact_dir: Path = item["fact_dir"]
        if fact_dir.exists():
            facts_loose += sum(1 for p in fact_dir.iterdir() if p.is_file())
        if item["called_tool"]:
            run_root: Path = item["run_root"]
            if run_root.exists():
                runs_loose += sum(1 for p in run_root.rglob("*") if p.is_file())
            task_path = env.store.storage.task_path(item["task_id"])
            for candidate in (task_path, task_path.with_name(task_path.name + ".lock")):
                if candidate.exists():
                    tasks_loose += 1
            member_path = history_dir.joinpath(*task_history._member_parts(item["task_id"]))
            if member_path.exists():
                members_loose += 1
    return {
        "context_bundles": bundles_loose,
        "runtime_facts": facts_loose,
        "runs": runs_loose,
        "tasks": tasks_loose,
        "task_history_members": members_loose,
        "total": bundles_loose + facts_loose + runs_loose + tasks_loose + members_loose,
    }


@pytest.fixture(scope="module", params=CHANNELS)
def synthesized_day(tmp_path_factory, request):
    base_dir = tmp_path_factory.mktemp(f"ag21-{request.param}").resolve()
    base_now = time.time()
    env = _build_owner_env(base_dir, request.param, imported_at=base_now - 600.0)
    compact_agent = SimpleNamespace(
        home_paths=env.home,
        backend=SimpleNamespace(name="echo", model_name="synthetic-echo"),
    )
    compact_policy = RuntimeCompactPolicy(
        context_window_tokens=4000, trigger_percent=80, trigger_tokens=3200,
        recovery_target_percent=50, recovery_target_tokens=2000,
        allow_persistent_apply=True, recent_tail_max_turns=2, recent_tail_tokens=200,
        failure_threshold=3, failure_cooldown_seconds=300.0,
    )
    settled: list[dict] = []
    all_message_ids: list[str] = []
    pending_compact_rows = []
    padding = "合成回合历史消息载荷-" * 110

    for index in range(TOTAL_TURNS_COUNT):
        turn_now = base_now + index * 2.0
        called_tool = index % 2 == 1
        req_id = f"turn-{index:03d}"
        run_id = f"run-{index:03d}"
        task_id = f"task-{index:03d}"
        user_msg = env.store.messages.append({
            "thread_id": env.thread_id,
            "role": "user",
            "content": f"User turn {index}: {padding}",
            "now": turn_now,
        })
        asst_msg = env.store.messages.append({
            "thread_id": env.thread_id,
            "role": "assistant",
            "content": f"Assistant turn {index} (tool={called_tool}): {padding}",
            "now": turn_now + 0.5,
        })
        all_message_ids.extend((user_msg.message_id, asst_msg.message_id))
        pending_compact_rows.extend((user_msg, asst_msg))

        bundle_res = build_main_context_bundle(MainContextBundleRequest(
            root=env.workspace,
            home_paths=env.home,
            user_prompt=f"Synthetic prompt {index}",
            request_id=req_id,
            run_id=run_id,
            task_id=task_id,
            save=True,
        ))
        write_runtime_fact_source(RuntimeFactSourceRequest(
            root=env.root,
            request_id=req_id,
            run_id=run_id,
            task_id=task_id,
            user_prompt=f"Synthetic prompt {index}",
            status="running",
            phase="started",
        ))

        run_root = None
        call_id = f"call-{index:03d}"
        externalized_ref = ""
        if called_tool:
            if index % 4 == 1:
                # 前台会话回合首次调工具：经真实 promote_current_conversation_task 晋升任务并建运行目录。
                current_params = SimpleNamespace(
                    task_attributes={"conversation_thread_id": env.thread_id},
                    task_id=task_id,
                    run_id=run_id,
                    request_id=req_id,
                    prompt=f"Synthetic prompt {index}",
                    root_user_prompt=f"Synthetic prompt {index}",
                    host_channel_actor=None,
                )
                host_agent = SimpleNamespace(
                    root=env.workspace,
                    home_paths=env.home,
                    config=SimpleNamespace(
                        run_task_workspace_enabled=True,
                        workspace_task_path_template="tasks/{date}/{task_slug}",
                    ),
                    conversation_store=env.store,
                    subagents=None,
                    _current_run_params=current_params,
                    _current_run_task_workspace="",
                )
                promoted = promote_current_conversation_task(host_agent, goal=f"Tool goal {index}")
                assert promoted is not None and promoted.task_path
                run_root = Path(promoted.task_path)
                archive_root = env.root
            else:
                # 后台/运行工作区回合调工具：任务索引与外置产物写在 runs/<日>/<键>/work/blobs/tool_outputs/。
                key = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:24]
                with env.store.tasks.transition_guard(task_id):
                    env.store.tasks.bind(
                        {
                            "thread_id": env.thread_id,
                            "task_id": task_id,
                            "goal": f"Scheduled tool goal {index}",
                            "status": "active",
                            "now": turn_now,
                        },
                        pack_origin=TASK_LINK_PACK_ORIGIN,
                    )
                ws_paths = ensure_run_workspace(EnsureRunWorkspaceRequest(
                    home=env.root,
                    template=f"runs/{{date}}/{key}",
                    task_name=f"tool-turn-{index:03d}",
                    user_prompt=f"Synthetic prompt {index}",
                    request_id=req_id,
                    run_id=run_id,
                    task_id=task_id,
                    owner_id=env.home.owner_id,
                    owner_home=str(env.root),
                    source="background_main_agent",
                    task_link_store=env.conv_rel,
                ))
                run_root = ws_paths.root
                archive_root = ws_paths.work_dir

            if index == 199:
                # 覆盖 >512 KiB 的 blob_v1 侧文件外置产物。
                tool_output = f"blob-turn-{index}\n" + ("B" * (530 * 1024))
                force_ext = True
            elif index % 10 == 3 or index % 10 == 1:
                tool_output = f"externalized-turn-{index}\n" + ("E" * 16384)
                force_ext = True
            else:
                tool_output = f"small-tool-result-{index}"
                force_ext = False

            ext_record = externalize_tool_output_record(ExternalizeToolOutputRequest(
                root=archive_root,
                tool="read_file",
                call_id=call_id,
                output=tool_output,
                ok=True,
                status="ok",
                run_id=run_id,
                attempt_id=f"attempt-{index:03d}",
                turn_id=req_id,
                task_id=task_id,
                request_id=req_id,
                conversation_request_id=req_id,
                force_externalize=force_ext,
                parameters={"path": "sample.txt", "line": index},
                model_parameters={"path": "sample.txt", "line": index},
            ))
            if ext_record.get("output_externalized"):
                externalized_ref = str(ext_record["scoped_call_id"])
            update_main_context_bundle_artifacts(MainContextBundleArtifactUpdateRequest(
                context_bundle_path=bundle_res.json_path,
                workspace_root=env.root,
                request_id=req_id,
                run_id=run_id,
                task_id=task_id,
            ))
            with env.store.tasks.transition_guard(task_id):
                closed = env.store.tasks.update_status({
                    "task_id": task_id,
                    "status": "completed",
                    "now": turn_now + 1.0,
                })
                assert closed.status == "completed"

        write_runtime_fact_source(RuntimeFactSourceRequest(
            root=env.root,
            request_id=req_id,
            run_id=run_id,
            task_id=task_id,
            user_prompt=f"Synthetic prompt {index}",
            response_text=f"Completed turn {index}",
            status="ok",
            phase="final",
            tool_rounds=1 if called_tool else 0,
            executed_tools=["read_file"] if called_tool else [],
        ))

        if (index + 1) % 25 == 0:
            thread_before = env.store.threads.require(env.thread_id)
            boundary = pending_compact_rows[-2]
            through = env.store.messages.byte_offset_after(env.thread_id, boundary.message_id)
            compact_slice = tuple(pending_compact_rows[:-1])
            summary = f"Day summary generation {thread_before.compact_generation + 1}"
            ckpt_id = checkpoints.write_compact_checkpoint(
                compact_agent,
                checkpoints.CompactCheckpointRequest(
                    thread=thread_before,
                    summary=summary,
                    operation_evidence={"generation": thread_before.compact_generation + 1},
                    compact_rows=compact_slice,
                    retained_tail=(pending_compact_rows[-1],),
                    source_end_byte_offset=through,
                    projected_tokens_before=3600,
                    projected_tokens_after=900,
                    policy=compact_policy,
                    forced=False,
                ),
            )
            env.store.threads.update_compact_state(
                env.thread_id,
                commit=ConversationCompactCommit(
                    summary=summary,
                    operation_evidence={"generation": thread_before.compact_generation + 1},
                    checkpoint_id=ckpt_id,
                    compacted_through_message_id=boundary.message_id,
                    compacted_through_byte_offset=through,
                    source_messages=thread_before.compact_source_messages + len(compact_slice),
                    source_tool_pairs=0,
                ),
                expected_generation=thread_before.compact_generation,
                now=turn_now + 1.5,
                compact_root=Path(env.home.owner_compact_dir),
            )
            pending_compact_rows = [pending_compact_rows[-1]]

        settled.append({
            "index": index,
            "called_tool": called_tool,
            "request_id": req_id,
            "run_id": run_id,
            "task_id": task_id,
            "call_id": call_id,
            "externalized_ref": externalized_ref,
            "json_path": Path(bundle_res.json_path),
            "md_path": Path(bundle_res.markdown_path),
            "fact_dir": env.root / "memory_archive" / "runtime_facts" / req_id,
            "run_root": run_root,
        })

    # 两个仍在进行的未结案回合（1 个无工具、1 个调工具）：同样早于宽限期写出，证明靠未结案状态而非时间幸存。
    open_plain_bundle = build_main_context_bundle(MainContextBundleRequest(
        root=env.workspace,
        home_paths=env.home,
        user_prompt="In-progress plain turn",
        request_id="open-plain",
        run_id="run-open-plain",
        task_id="task-open-plain",
        save=True,
    ))
    write_runtime_fact_source(RuntimeFactSourceRequest(
        root=env.root,
        request_id="open-plain",
        run_id="run-open-plain",
        task_id="task-open-plain",
        user_prompt="In-progress plain turn",
        status="running",
        phase="started",
    ))

    open_tool_task = "task-open-tool"
    open_tool_key = hashlib.sha256(open_tool_task.encode("utf-8")).hexdigest()[:24]
    open_tool_bundle = build_main_context_bundle(MainContextBundleRequest(
        root=env.workspace,
        home_paths=env.home,
        user_prompt="In-progress tool turn",
        request_id="open-tool",
        run_id="run-open-tool",
        task_id=open_tool_task,
        save=True,
    ))
    write_runtime_fact_source(RuntimeFactSourceRequest(
        root=env.root,
        request_id="open-tool",
        run_id="run-open-tool",
        task_id=open_tool_task,
        user_prompt="In-progress tool turn",
        status="running",
        phase="tool_loop",
    ))
    with env.store.tasks.transition_guard(open_tool_task):
        env.store.tasks.bind(
            {
                "thread_id": env.thread_id,
                "task_id": open_tool_task,
                "goal": "Active tool turn must never pack",
                "status": "active",
                "now": base_now + 500.0,
            },
            pack_origin=TASK_LINK_PACK_ORIGIN,
        )
    open_claim = env.store.claims.acquire({
        "thread_id": env.thread_id,
        "task_id": open_tool_task,
        "reason": "scheduled_job_due",
        "now": base_now + 500.0,
    })
    assert open_claim and open_claim["status"] == "running"
    open_ws = ensure_run_workspace(EnsureRunWorkspaceRequest(
        home=env.root,
        template=f"runs/{{date}}/{open_tool_key}",
        task_name="open-tool-turn",
        user_prompt="In-progress tool turn",
        request_id="open-tool",
        run_id="run-open-tool",
        task_id=open_tool_task,
        owner_id=env.home.owner_id,
        owner_home=str(env.root),
        source="background_main_agent",
        task_link_store=env.conv_rel,
    ))
    externalize_tool_output_record(ExternalizeToolOutputRequest(
        root=open_ws.work_dir,
        tool="read_file",
        call_id="call-open",
        output="active-tool-output",
        ok=True,
        status="ok",
        run_id="run-open-tool",
        attempt_id="attempt-open",
        turn_id="open-tool",
        task_id=open_tool_task,
        request_id="open-tool",
        conversation_request_id="open-tool",
    ))

    # 再写一份最后的已结案快照刷新本日 latest_context_bundle.json，使前面全部回合满足 <= latest 副本水位。
    tail_bundle = build_main_context_bundle(MainContextBundleRequest(
        root=env.workspace,
        home_paths=env.home,
        user_prompt="Latest anchor snapshot",
        request_id="open-latest-anchor",
        run_id="run-open-anchor",
        task_id="task-open-anchor",
        save=True,
    ))
    write_runtime_fact_source(RuntimeFactSourceRequest(
        root=env.root,
        request_id="open-latest-anchor",
        run_id="run-open-anchor",
        task_id="task-open-anchor",
        user_prompt="Latest anchor snapshot",
        status="running",
        phase="started",
    ))

    unsettled_paths = [
        Path(open_plain_bundle.json_path),
        Path(open_plain_bundle.markdown_path),
        env.root / "memory_archive" / "runtime_facts" / "open-plain" / "task.json",
        Path(open_tool_bundle.json_path),
        Path(open_tool_bundle.markdown_path),
        env.root / "memory_archive" / "runtime_facts" / "open-tool" / "task.json",
        env.store.storage.task_path(open_tool_task),
        task_history.history_root(env.store.storage.thread_path(env.thread_id)).joinpath(
            *task_history._member_parts(open_tool_task)
        ),
        *(sorted(p for p in open_ws.root.rglob("*") if p.is_file())),
        Path(tail_bundle.json_path),
        Path(tail_bundle.markdown_path),
        env.root / "memory_archive" / "runtime_facts" / "open-latest-anchor" / "task.json",
    ]
    unsettled_before = _file_stamps(unsettled_paths)
    pre_pack_latest = latest_main_context_bundle_path(env.home)
    pre_pack_snapshots = _read_all_turn_snapshots(env, settled)
    loose_before = _count_settled_loose_files(env, settled)

    # 推进时钟到结案宽限期后的下一次 owner 维护（不 sleep），跑完这一轮到期维护续片。
    newest_mtime = max(p.stat().st_mtime for p in unsettled_paths)
    maintain_now = max(base_now + TOTAL_TURNS_COUNT * 2.0, newest_mtime) + TURN_FILE_PACK_GRACE_SECONDS + 120.0
    ticks = 0
    for _ in range(160):
        if not owner_maintenance.owner_maintenance_due(env.root, now=maintain_now):
            break
        result = owner_maintenance.invoke_owner_maintenance(
            owner_maintenance.run_owner_retention_if_due,
            env.home,
            now=maintain_now,
        )
        ticks += 1
        if not result.ran:
            break

    archive_index_dir = env.conv_root / "messages" / "archive" / env.thread_id / "index"
    archive_index_files = sorted(
        p.relative_to(archive_index_dir).as_posix()
        for p in archive_index_dir.rglob("*")
        if p.is_file()
    )
    loose_after = _count_settled_loose_files(env, settled)
    return SimpleNamespace(
        env=env,
        settled=settled,
        all_message_ids=all_message_ids,
        unsettled_paths=unsettled_paths,
        unsettled_before=unsettled_before,
        pre_pack_latest=pre_pack_latest,
        pre_pack_snapshots=pre_pack_snapshots,
        loose_before=loose_before,
        loose_after=loose_after,
        archive_index_files=archive_index_files,
        ticks=ticks,
    )


def test_packed_turns_and_archived_messages_read_back_identically(synthesized_day):
    day = synthesized_day
    env = day.env

    # 进行中的未结案回合（含调工具的活跃运行目录与任务链接）一个文件都没被动。
    assert _file_stamps(day.unsettled_paths) == day.unsettled_before
    assert latest_main_context_bundle_path(env.home) == day.pre_pack_latest

    # 200 个已结案回合（100 无工具 + 100 调工具）经现有读取入口逐个读回，内容与打包前完全一致。
    post_pack_snapshots = _read_all_turn_snapshots(env, day.settled)
    assert post_pack_snapshots == day.pre_pack_snapshots

    # 冷转归档 + 热尾共 400 条消息在本版与 1208 回滚版本下均可完整读回（含冷消息索引查找）。
    live_rows, live_errors = env.store.messages.recent_report(env.thread_id, limit=0)
    assert not live_errors
    assert [row.message_id for row in live_rows] == day.all_message_ids
    for sample_id in (day.all_message_ids[0], day.all_message_ids[100], day.all_message_ids[250]):
        found = cold_message_lookup(env.store.storage.message_path(env.thread_id), f"id:{sample_id}")
        assert found is not None and found[0].message_id == sample_id
    with FrozenReaders() as readers:
        tree_1208, env_1208 = readers._tree(RELEASE_1208)
        proc = subprocess.run(
            [sys.executable, "-B", "-X", "gil=0", "-c", _READ_1208_MESSAGES],
            cwd=tree_1208,
            env=env_1208,
            input=json.dumps([str(env.conv_root), env.thread_id, day.all_message_ids[0]]),
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        assert json.loads(proc.stdout.strip()) == day.all_message_ids


def test_settled_tool_turns_pack_on_next_maintenance_and_archive_index_merges(synthesized_day):
    day = synthesized_day
    # 原来 3244：100 个用过工具的回合，每个少预建 10 个没有内容的协作、清单文件和锁。
    assert day.loose_before["total"] == 2244, day.loose_before
    assert day.loose_after["total"] == 0, (
        f"settled loose files remained after maintenance (ticks={day.ticks}): "
        f"before={day.loose_before}, after={day.loose_after}"
    )
    assert ".nodes.sqlite3" in day.archive_index_files
    assert len(day.archive_index_files) <= ARCHIVE_INDEX_MAX_FILES_COUNT, (
        f"archive index still has {len(day.archive_index_files)} files: {day.archive_index_files[:12]}"
    )
