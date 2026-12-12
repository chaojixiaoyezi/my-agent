"""Wave 3 consolidated tests (test_consolidated_c10_g1.py).

Merged sources:
- test_v15_rework_asset_history_recovery.py: R5：真实工具回滚、提交后单次 I/O 错误与冷实例恢复。
- test_v15_rework_r2_published_contracts.py: 发布身份的真实存储/工具/执行往返；外部模型与IM不属于本切片。
- test_v15_rework_wake_recovery.py: R6：单次迁移读盘失败后的同进程恢复，真实 Client/Gateway/Store/消费者。
- test_v15_w11_background_agent_quota.py: W11：额度沿canonical身份及跨进程门，重放不重新占槽。
- test_v15_w11_unassigned_agents.py: W11：真实null归属及身份/当前工作两个独立观察层。
- test_v15_w12_compact_latency.py: 验证摘要输出预算、缓存前缀和一次选区；模型调用只用本地替身。
"""

import errno
import json
import multiprocessing
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from threading import Event, Lock, Thread
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.descriptor import (
    AssetDescriptor,
)
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.assets.workspace_assets import commit_asset_batch
from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.backends.tool_protocol_adapter import anthropic_tool_choice
from agent_py_agent.agent.conversation import (
    compact,
)
from agent_py_agent.agent.conversation import (
    compact_request_budget as budget,
)
from agent_py_agent.agent.conversation import (
    store_wake_publication as publication,
)
from agent_py_agent.agent.conversation.auxiliary_model_call import generate_auxiliary_model_response
from agent_py_agent.agent.conversation.business_contracts import BackgroundAgentIdentity
from agent_py_agent.agent.conversation.compact_message_source import CompactMessageSource
from agent_py_agent.agent.conversation.compact_projection import ConversationCompactProjection
from agent_py_agent.agent.conversation.compact_provider_surface import (
    ConversationCompactProviderSurface,
)
from agent_py_agent.agent.conversation.host_actor import HostChannelActor
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft, SessionTaskUpdate
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.prompting_parts.cache_layout import CacheStructuredPrompt
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.tooling.runtime_contracts import ToolChoice
from agent_py_agent.tests.test_compact_cache_surface_fit import _capturing_backend, _compact_request
from agent_py_agent.tests.test_compact_calibrated_candidate_gate import _calibration
from agent_py_agent.tests.test_compact_capacity_facts import _transcript_case
from agent_py_agent.tests.test_compact_request_budget import _request, _request_between_budgets
from agent_py_agent.tests.test_mega_business_api_actions import native_http as native_http
from agent_py_agent.tests.test_v14_r1_task_wake_bootstrap import (
    _fd_count,
    _legacy_root,
    _tool_dispatch,
    _w5_unknown_index,
)
from agent_py_agent.tests.test_v14_w5_background_wakes import (
    assign,
    finish_retirement,
    producer_service,
    runtime_case,
    task_wakes,
)

# ==========================================================================
# 资产提交和中断恢复。

def script_descriptor(**kwargs):
    return AssetDescriptor('demo', 'script', 'demo', **kwargs)


def batch_script(code, **options):
    return {'descriptor': script_descriptor().to_dict(), 'code': code, **options}


@contextmanager
def no_fd_growth():
    directory = '/dev/fd' if os.path.isdir('/dev/fd') else '/proc/self/fd'
    before = len(os.listdir(directory))
    try:
        yield
    finally:
        fd_delta = len(os.listdir(directory)) - before
        assert fd_delta == 0


@pytest.mark.parametrize('outcome', ['success', 'failure', 'cancellation'])
def test_precommit_outcomes_never_publish_candidate_or_leak_fds(tmp_path, monkeypatch, outcome):
    store = ScriptStore(tmp_path)
    store.save_script(script_descriptor(), 'print(1)\n')
    original = store._put
    rejected = []

    def put(asset_id, name, content):
        if name == 'main.py' and content == 'print(2)\n' and outcome != 'success':
            rejected.append(content)
            raise KeyboardInterrupt() if outcome == 'cancellation' else OSError('simulated I/O error')
        return original(asset_id, name, content)

    monkeypatch.setattr(store, '_put', put)
    with no_fd_growth():
        if outcome == 'success':
            store.save_script(script_descriptor(), 'print(2)\n')
        else:
            with pytest.raises(KeyboardInterrupt if outcome == 'cancellation' else OSError):
                store.save_script(script_descriptor(), 'print(2)\n')
            assert rejected == ['print(2)\n']
            assert ScriptStore(tmp_path).get_script('demo')['code'] == 'print(1)\n'
        ScriptStore(tmp_path).save_script(script_descriptor(), 'print(3)\n')
        assert ScriptStore(tmp_path).get_script('demo')['code'] == 'print(3)\n'
        assert not (tmp_path / 'data/asset_evolution/versions').exists()


@pytest.mark.parametrize('committed', [False, True])
def test_batch_interruption_recovers_only_the_committed_snapshot(tmp_path, monkeypatch, committed):
    from agent_py_agent.agent.assets import workspace_assets as batch

    commit_asset_batch([batch_script('print(1)\n')], owner_home=tmp_path)
    original = batch._finish_batch if committed else batch._put_text

    def finish(root, journal, *, admission=None):
        raise KeyboardInterrupt()

    def put(root, parts, content):
        if tuple(parts) == ('scripts', 'demo', 'main.py') and content == 'print(2)\n':
            raise KeyboardInterrupt()
        return original(root, parts, content)

    monkeypatch.setattr(batch, '_finish_batch' if committed else '_put_text', finish if committed else put)
    with no_fd_growth():
        with pytest.raises(KeyboardInterrupt):
            commit_asset_batch([batch_script('print(2)\n')], owner_home=tmp_path)
        if committed:
            journal = json.loads((tmp_path / '.asset-batch.json').read_text())
            assert journal['committed'] is True
        monkeypatch.setattr(batch, '_finish_batch' if committed else '_put_text', original)
        recovered = ScriptStore(tmp_path).get_script('demo')
        assert recovered['code'] == ('print(2)\n' if committed else 'print(1)\n')
        ScriptStore(tmp_path).save_script(script_descriptor(), 'print(3)\n')
        assert ScriptStore(tmp_path).get_script('demo')['code'] == 'print(3)\n'
        assert not (tmp_path / '.asset-batch.json').exists()




def test_same_asset_writers_serialize_and_stale_cas_cannot_overwrite(tmp_path, monkeypatch):

    ScriptStore(tmp_path).save_script(script_descriptor(), 'print(1)\n')
    entered, release, attempted = Event(), Event(), Event()
    guard, observed = Lock(), {'active': 0, 'peak': 0, 'calls': 0}
    original = ScriptStore._write
    results, errors = [], []

    def publish(store, *args, **kwargs):
        with guard:
            observed['active'] += 1
            observed['calls'] += 1
            observed['peak'] = max(observed['peak'], observed['active'])
        try:
            entered.set()
            assert release.wait(10), 'bounded release timed out'
            return original(store, *args, **kwargs)
        finally:
            with guard:
                observed['active'] -= 1

    def save(code, *, second=False):
        if second:
            attempted.set()
        try:
            results.append(ScriptStore(tmp_path).save_script(script_descriptor(), code, expected_revision=1))
        except Exception as exc:
            errors.append(exc)

    monkeypatch.setattr(ScriptStore, '_write', publish)
    first = Thread(target=save, args=('print(2)\n',))
    second = Thread(target=save, args=('print(3)\n',), kwargs={'second': True})
    with no_fd_growth():
        first.start()
        try:
            assert entered.wait(10)
            second.start()
            assert attempted.wait(10)
            assert observed['active'] == 1
        finally:
            release.set()
            first.join(10)
            if second.ident is not None:
                second.join(10)
        assert not first.is_alive() and not second.is_alive()
        assert observed == {'active': 0, 'peak': 1, 'calls': 1}
        assert len(results) == len(errors) == 1
        assert isinstance(errors[0], ValueError) and str(errors[0]).startswith('ASSET_REVISION_CONFLICT:')
        assert ScriptStore(tmp_path).get_script('demo')['code'] == 'print(2)\n'
        assert ScriptStore(tmp_path).get_script('demo')['revision'] == 2



def test_real_recurring_schedule_runs_again_after_normal_summary_fold(tmp_path):
    from agent_py_agent.tests.test_plan_w8_schedule_target import asset_case

    case = asset_case(tmp_path)
    repository = case.agent.scheduler_repository
    home = case.agent.home_paths.owner_home_dir
    initial = case.scripts.get_script('scheduled_script')
    frozen = []
    for due in (1000, 1600):
        case.agent.scheduler_service.enqueue_ready_runs(now=due)
        queued = repository.queued_runs(now=due)
        assert len(queued) == 1
        frozen.append(json.loads(json.dumps(queued[0])))
        case.scheduler.tick(now=due + 1)
        case.scheduler.tick(now=due + 2)
        history, errors = repository.history()
        assert errors == [] and len(history) == len(frozen)
        by_id = {row['run_id']: row for row in history}
        for before in frozen:
            row = by_id[before['run_id']]
            assert row['status'] == 'done', row
            for key in ('owner', 'job_id', 'scheduled_for', 'execution_definition_ref', 'execution_target'):
                assert row[key] == before[key]
            assert row['model_call_count'] == 0
            assert row['structured_result']['output_data'] == {'ok': True, 'value': 7}
        if due == 1000:
            # 真实runner已经非阻塞记摘要；仅显式折叠才改变canonical存储revision。
            summary = case.scripts.get_script('scheduled_script')
            assert summary['runtime_summary']['run_count'] == 1
            assert summary['revision'] == initial['revision']
            folded = case.scripts.fold_run_summaries('scheduled_script')
            assert folded['revision'] > initial['revision']
            assert folded['execution_definition_ref'] == initial['execution_definition_ref']
            assert not (home / 'data/asset_evolution/versions').exists()
    assert len({row['run_id'] for row in frozen}) == 2
    assert case.agent.backend.prompts == []


# Source: agent_py_agent/tests/test_v15_rework_wake_recovery.py
# R6：单次迁移读盘失败后的同进程恢复，真实 Client/Gateway/Store/消费者。
# ==========================================================================

def _unknown_after_normal_turn(case):
    """保留真实已处理发布账，将唯一派生库降为受支持的旧 unknown schema。"""
    host, _client, _sid, view, model, scheduler = case
    store, thread_id = host.conversation_store, view["agent_id"]
    earlier = assign(case, "r6-before-migration")
    scheduler.tick_thread(thread_id)
    assert store.session_tasks.require(earlier).status == "done" and model.calls == 1
    record = next(store.storage.wake_dedupe_dir.glob("*.json"))
    proof = record.read_bytes()
    store.storage.wake_task_index_path.unlink()
    _w5_unknown_index(store.storage)
    return record, proof


def _transient_migration(case, monkeypatch, record):
    """只在一个原发布记录的文件读取边界制造一次 EIO，不替换生产恢复路线。"""
    host = case[0]
    store = host.conversation_store
    read_text, failures = Path.read_text, []

    def read(path, *args, **kwargs):
        if path == record and not failures:
            failures.append(path)
            raise OSError(errno.EIO, "simulated I/O error")
        return read_text(path, *args, **kwargs)

    before = _fd_count()
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", read)
        reopened = ConversationStore(store.storage.root)
    assert failures == [record]
    assert publication._task_index_coverage(reopened.storage) == "unknown"
    assert _fd_count() == before








def test_complete_responsibility_recovery_keeps_point_access(tmp_path, monkeypatch):
    from agent_py_agent.tests.test_v14_w5_background_wakes import (
        responsibility_raise,
        responsibility_report,
        responsibility_store,
    )

    store = responsibility_store(tmp_path)
    for number in range(80):
        signal = responsibility_raise(store, f"history-{number}", task=f"stask-old-{number}")
        store.wakes.mark_handled(signal.wake_signal_id)
    live = responsibility_raise(store)
    reads, read_text = [], Path.read_text

    def read(path, *args, **kwargs):
        reads.append(path)
        return read_text(path, *args, **kwargs)

    def no_scan(*args, **kwargs):
        raise AssertionError("complete point access must not rebuild or scan canonical history")

    before = _fd_count()
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", read)
        patch.setattr(Path, "glob", no_scan)
        patch.setattr(Path, "rglob", no_scan)
        patch.setattr(publication, "_rebuild_task_index_locked", no_scan)
        store.wakes.recover_task_responsibility_index(blocking=False)
        rows, error = responsibility_report(store)
    assert error is None and [row["wake_signal_id"] for row in rows] == [live.wake_signal_id]
    assert reads == [store.storage.wake_dedupe_path(live.thread_id, live.dedupe_key), store.storage.wake_signal_path(live)]
    assert _fd_count() == before
    with closing(publication._task_index_connection(store.storage)) as connection:
        assert connection.execute("SELECT count(*) FROM locators").fetchone()[0] == 1




def _unknown_store(tmp_path):
    root, live = _legacy_root(tmp_path)
    store = ConversationStore(root, initialize=False)
    _w5_unknown_index(store.storage)
    return store, live


def test_concurrent_recovery_and_nonblocking_contention_close_all_handles(tmp_path, monkeypatch):
    store, live = _unknown_store(tmp_path)
    record = store.storage.wake_dedupe_path(live.thread_id, live.dedupe_key)
    reading, release, competing = Event(), Event(), Event()
    read_text, failures, builds = Path.read_text, [], []
    rebuild = publication._rebuild_task_index_locked

    def counted(storage):
        builds.append(storage.root)
        return rebuild(storage)

    def read(path, *args, **kwargs):
        if path == record:
            reading.set()
            assert release.wait(5), "test did not release canonical read"
        return read_text(path, *args, **kwargs)

    def recover(*, competitor=False):
        try:
            if competitor:
                competing.set()
            store.wakes.recover_task_responsibility_index()
        except BaseException as exc:  # noqa: BLE001 - 在线程收口后交回主线程
            failures.append(exc)

    before = _fd_count()
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", read)
        patch.setattr(publication, "_rebuild_task_index_locked", counted)
        first, second = Thread(target=recover, daemon=True), Thread(target=lambda: recover(competitor=True), daemon=True)
        first.start()
        try:
            assert reading.wait(5)
            # 先在竞争者尚未打开自己的FD时测非阻塞清理，避免把它的合法在途FD当成本次泄漏。
            busy_fds = _fd_count()
            with pytest.raises(BlockingIOError):
                store.wakes.recover_task_responsibility_index(blocking=False)
            assert _fd_count() == busy_fds
            second.start()
            assert competing.wait(5)
        finally:
            release.set()
            first.join(5)
            if second.ident is not None:
                second.join(5)
    assert not first.is_alive() and not second.is_alive() and not failures, failures
    assert builds == [store.storage.root]
    assert _fd_count() == before
    assert store.wakes.task_responsibility_report(live.thread_id, "stask-live") == (
        [{"wake_signal_id": live.wake_signal_id, "phase": "published"}], None)


@pytest.mark.parametrize("missing", [False, True], ids=["legacy-unknown", "missing-index"])
@pytest.mark.parametrize("interruption", [OSError(errno.EIO, "simulated I/O error"), KeyboardInterrupt()], ids=["EIO", "cancel"])
def test_failed_or_cancelled_migration_releases_retry_and_resources(tmp_path, monkeypatch, missing, interruption):
    store, live = _unknown_store(tmp_path)
    if missing:
        store.storage.wake_task_index_path.unlink()
    record = store.storage.wake_dedupe_path(live.thread_id, live.dedupe_key)
    read_text, failures = Path.read_text, []

    def read(path, *args, **kwargs):
        if path == record and not failures:
            failures.append(path)
            raise interruption
        return read_text(path, *args, **kwargs)

    before = _fd_count()
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", read)
        if isinstance(interruption, OSError):
            # ensure_dirs保留非致命打开合同，读者仍明确unknown。
            ConversationStore(store.storage.root)
        else:
            with pytest.raises(KeyboardInterrupt):
                ConversationStore(store.storage.root)
    assert failures == [record] and publication._task_index_coverage(store.storage) == "unknown"
    assert store.wakes.task_responsibility_report(live.thread_id, "stask-live")[1] is not None
    assert _fd_count() == before
    ConversationStore(store.storage.root)
    assert publication._task_index_coverage(store.storage) == "complete"
    assert _fd_count() == before


def test_readonly_unknown_report_does_not_repair_or_mutate(tmp_path, monkeypatch):
    store, live = _unknown_store(tmp_path)
    before = {path: path.read_bytes() for path in store.storage.root.rglob("*") if path.is_file()}

    def no_scan(*args, **kwargs):
        raise AssertionError("read-only unknown coverage must not initiate writable recovery")

    fds = _fd_count()
    with monkeypatch.context() as patch:
        patch.setattr(publication, "_rebuild_task_index_locked", no_scan)
        patch.setattr(Path, "glob", no_scan)
        patch.setattr(Path, "rglob", no_scan)
        readonly = ConversationStore(store.storage.root, initialize=False)
        for _ in range(3):
            rows, error = readonly.wakes.task_responsibility_report(live.thread_id, "stask-live")
            assert rows == [] and error is not None
    assert _fd_count() == fds
    assert {path: path.read_bytes() for path in store.storage.root.rglob("*") if path.is_file()} == before


def test_recovery_rejects_shared_to_exclusive_upgrade(tmp_path):
    store, live = _unknown_store(tmp_path)
    before = _fd_count()
    with store.wakes.task_responsibility_guard(live.thread_id, "stask-live"):
        with pytest.raises(RuntimeError, match="task guard"):
            store.wakes.recover_task_responsibility_index(blocking=False)
    store.wakes.recover_task_responsibility_index()
    assert publication._task_index_coverage(store.storage) == "complete" and _fd_count() == before


def test_corrupt_source_throttle_is_once_per_index_generation(tmp_path, monkeypatch):
    store, live = _unknown_store(tmp_path)
    record = store.storage.wake_dedupe_path(live.thread_id, live.dedupe_key)
    proof = record.read_bytes()
    record.write_text("{", encoding="utf-8")
    rebuild, builds = publication._rebuild_task_index_locked, []

    def counted(storage):
        builds.append(storage.root)
        return rebuild(storage)

    before = _fd_count()
    with monkeypatch.context() as patch:
        patch.setattr(publication, "_rebuild_task_index_locked", counted)
        for _ in range(3):
            ConversationStore(store.storage.root)
        assert len(builds) == 1
        for _ in range(2):
            with pytest.raises(DataCorruptionError):
                store.wakes.recover_task_responsibility_index()
        assert len(builds) == 1 and record.read_text() == "{"
        assert store.wakes.task_responsibility_report(live.thread_id, "stask-live")[1] is not None
        # 显式原子重建是新代，不允许旧代的坏账节流阻断下一代健康迁移。
        record.write_bytes(proof)
        _force_task_index_rebuild(store.storage)
        store.storage.wake_task_index_path.unlink()
        _w5_unknown_index(store.storage)
        ConversationStore(store.storage.root)
        assert len(builds) == 3 and publication._task_index_coverage(store.storage) == "complete"
    assert _fd_count() == before


def test_writable_recovery_preserves_original_io_cause(tmp_path, monkeypatch):
    store, live = _unknown_store(tmp_path)
    record = store.storage.wake_dedupe_path(live.thread_id, live.dedupe_key)
    read_text = Path.read_text
    error = OSError(errno.EIO, "simulated I/O error")

    def read(path, *args, **kwargs):
        if path == record:
            raise error
        return read_text(path, *args, **kwargs)

    before = _fd_count()
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", read)
        with pytest.raises(DataCorruptionError) as caught:
            store.wakes.recover_task_responsibility_index()
    assert caught.value.__cause__ is error
    assert _fd_count() == before









# ==========================================================================
# Source: agent_py_agent/tests/test_v15_w11_background_agent_quota.py
# W11：额度沿canonical身份及跨进程门，重放不重新占槽。
# ==========================================================================





# LLM: pytest仅构造配置并检查参数注册表，验证后台额度默认值、零值及非法类型/负数边界；不写部署配置或运行模型。
# 函数用途: 检查后台助手额度属于不可由普通用户改写的部署安全参数。
def test_config_default_validation_and_admin_boundary():
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.settings.parameter_registry import parameter_registry
    assert AgentConfig().max_background_agents == AgentConfig().max_subagents
    assert AgentConfig().max_background_agents == 0
    for invalid in (-1, True, "8", 1.5):
        with pytest.raises((ValueError, TypeError)):
            AgentConfig()
    spec = parameter_registry()["max_background_agents"]
    assert spec.tier == "deployment" and not spec.writable
    assert spec.safety == "boundary"

















# ==========================================================================
# Source: agent_py_agent/tests/test_v15_w11_unassigned_agents.py
# W11：真实null归属及身份/当前工作两个独立观察层。
# ==========================================================================






















# ==========================================================================
# Source: agent_py_agent/tests/test_v15_w12_compact_latency.py
# 验证摘要输出预算、缓存前缀和一次选区；模型调用只用本地替身。
# ==========================================================================

# LLM: 调用只记录实际请求选项，列表在浅拷贝后仍共用；不发 HTTP。
# 类用途: 观察压缩请求实际使用的输出上限。
class RecordingBackend:
    # LLM: 每个用例独立保存请求，主请求上限故意大于摘要上限。
    # 函数用途: 准备可观察的本地后端。
    def __init__(self, cap):
        self.max_tokens = cap
        self.calls = []

    # LLM: 保留真实辅助调用签名，返回纯文本，不实现任何工具执行。
    # 函数用途: 捕获实际下发的输出上限及工具面。
    def generate(self, prompt, *, messages=None, tools=None, tool_choice=None, on_chunk=None, request_options=None):
        cap = getattr(request_options, 'max_output_tokens', None) or self.max_tokens
        self.calls.append((cap, tools, tool_choice))
        return ModelResponse(text='已验证的事实摘要', backend='local')


# LLM: 必须验证供应商入口的实际参数，而非仅断言常量存在。
# 函数用途: 摘要封顶由统一可配置预留决定，不抬高较小上限或修改共享后端。
@pytest.mark.parametrize('normal,expected', [(16384, 16384), (1024, 1024)])
def test_summary_output_cap_is_request_local(normal, expected):
    request = _request('已完成的事实')
    backend = RecordingBackend(normal)
    agent = SimpleNamespace(backend=backend, config=SimpleNamespace(model_context_window_tokens=100000))
    response = budget.generate_bounded_compact_response(replace(request, agent=agent))
    assert response.text == '已验证的事实摘要'
    assert backend.calls[0][0] == expected
    assert backend.max_tokens == normal


# LLM: 冻结主请求选择策略及 schema，前台不能用另一个 auto/none 改写缓存面。
# 函数用途: 逐字段比较传入与发出的前台前缀。
@pytest.mark.parametrize('choice', [None, ToolChoice.auto('foreground'), ToolChoice.specific('read_file')])
def test_foreground_tools_choice_and_system_are_unchanged(monkeypatch, choice):
    request = replace(_request('按原样总结'), tool_choice=choice)
    original = deepcopy((request.tools, request.tool_choice, request.messages, request.system_instruction))
    calls = []
    monkeypatch.setattr(budget, 'generate_auxiliary_model_response', lambda r: calls.append(r) or ModelResponse(text='事实', backend='local'))
    budget.generate_bounded_compact_response(request)
    assert len(calls) == 1
    assert (calls[0].tools, calls[0].messages, calls[0].system_instruction) == (original[0], original[2], original[3])
    assert anthropic_tool_choice(calls[0].tool_choice or ToolChoice.auto()) == anthropic_tool_choice(choice or ToolChoice.auto())
    if choice is not None:
        assert calls[0].tool_choice == choice
    assert (request.tools, request.tool_choice, request.messages, request.system_instruction) == original


# LLM: 请求大小处于原始无工具预算之外，但冻结校准后可容纳，禁止误切分或丢工具。
# 函数用途: 工具调用响应只触发一次缓存安全修复，并使用校准计量。
def test_tool_reply_repair_uses_calibrated_same_prefix(monkeypatch):
    base = _request('')
    request = _request_between_budgets(base, budget.compact_summary_budget(base.agent), budget.compact_cache_surface_budget(base.agent))
    calls = []

    # LLM: 第一条结构化工具块是无效摘要，不得执行；第二条提供正文。
    # 函数用途: 捕获两次摘要请求并控制响应形状。
    def generate(candidate):
        calls.append(candidate)
        return ModelResponse(text='事实' if len(calls) > 1 else '', backend='local',
                             tool_use_blocks=[] if len(calls) > 1 else [{'id': 'unused', 'name': 'read_file', 'input': {}}])

    monkeypatch.setattr(budget, 'generate_auxiliary_model_response', generate)
    source = CompactMessageSource(lambda: iter(request.messages), preserve_prefix=True)
    result = budget.generate_bounded_compact_response(replace(request, messages=None), message_source=source, calibration=_calibration())
    assert result.text == '事实' and len(calls) == 2
    assert anthropic_tool_choice(calls[0].tool_choice or ToolChoice.auto()) == anthropic_tool_choice(
        request.tool_choice or ToolChoice.auto())
    assert anthropic_tool_choice(calls[1].tool_choice) == {'type': 'none'}
    for candidate in calls:
        assert candidate.tools == request.tools
        assert candidate.messages == request.messages and candidate.system_instruction == request.system_instruction


# LLM: 闲置标志来自宿主调用，不从提示文案推断；通过真正摘要构造入口观察无工具请求。
# 函数用途: 闲置摘要允许冷请求，但不修改前台冻结面。
def test_idle_summary_drops_tools_only_for_idle_call(monkeypatch):
    surface = ConversationCompactProviderSurface(stable_prompt_prefix='稳定前缀', tools=({'name': 'read_file'},), system_instruction='原系统')
    agent = _request('').agent
    calls = []
    monkeypatch.setattr(budget, 'generate_auxiliary_model_response', lambda r: calls.append(r) or ModelResponse(text='事实', backend='local'))
    compact._summarize(agent, '', {}, [], call=compact._CompactSummaryCall(provider_surface=surface, idle_compact=True))
    assert len(calls) == 1 and calls[0].tools == [] and calls[0].tool_choice.mode == 'none'
    assert surface.tools == ({'name': 'read_file'},) and surface.system_instruction == '原系统'


# LLM: 指令只要求事实归档，仍保留完整用户要求、未完成请求和证据要求。
# 函数用途: 防止收紧摘要时丢掉必需章节。
def test_summary_instruction_is_direct_factual_archival():
    text = compact._conversation_summary_instruction({}, custom_instructions='', cache_safe=True)
    assert 'factual archival' in text
    assert 'meta commentary' in text
    assert 'User requirements' in text and 'Pending user requests' in text
    assert 'verified results' in text and 'Do not call tools' in text


# LLM: 真正 Store、候选、投影及 CAS 不替换；较软恢复目标不能导致第二次模型摘要。
# 函数用途: 在目标水位未达到但仍可容纳时只调用一次摘要模型。
def test_split_point_is_selected_before_the_single_summary_call(tmp_path, monkeypatch):
    agent, store, thread = _transcript_case(tmp_path, monkeypatch, turns=6)
    agent.backend.max_tokens = 64
    calls = []
    monkeypatch.setattr(budget, 'generate_auxiliary_model_response', lambda r: calls.append(r) or ModelResponse(text='真实已完成事实', backend='local'))
    surface = ConversationCompactProviderSurface('稳定前缀', (), '原系统')
    from agent_py_agent.agent.agent_core.model.context_pressure import model_request_input_ceiling
    from agent_py_agent.agent.agent_core.runtime.context_compactor import runtime_compact_policy

    policy = runtime_compact_policy(agent)
    ceiling = min(policy.trigger_tokens, model_request_input_ceiling(agent, policy.context_window_tokens))
    candidate_tokens = (policy.recovery_target_tokens + ceiling) // 2
    assert policy.recovery_target_tokens < candidate_tokens < ceiling

    # LLM: 该投影器是宿主的纯计量输入；候选落在软目标与硬上限之间。
    # 函数用途: 产生可提交但仍高于恢复目标的完整下一请求大小。
    def project(view):
        return ConversationCompactProjection(candidate_tokens if view.is_candidate else 12000, object())

    result = compact.prepare_conversation_context(agent, store, thread, options=compact.ConversationCompactOptions(
        current_prompt='继续原任务', provider_surface=surface, request_projector=project))
    assert result.compacted and len(calls) == 1
    assert result.projected_tokens == candidate_tokens
    assert store.threads.load(thread.thread_id).compact_generation == 1


# LLM: 用真实 Chat/Responses 序列化器，仅替换 HTTP 传输；比较前台载荷及有界摘要的真实字节字段。
# 函数用途: 统一摘要上限真正到达供应商载荷，工具、选择策略和历史前缀不变。
@pytest.mark.parametrize('provider,model,sequence_key,output_key', [
    ('openai_compatible', 'deepseek-v4-flash', 'messages', 'max_tokens'),
    ('openai_responses', 'gpt-6.1-sol', 'input', 'max_output_tokens'),
])
def test_real_provider_payload_has_cap_and_unchanged_foreground_prefix(provider, model, sequence_key, output_key):
    backend, agent, payloads = _capturing_backend(
        provider, model_name=model, api_base='https://fixture.invalid/v1', model_context_window_tokens=272000)
    normal_cap = backend.max_tokens
    request = replace(_compact_request(agent), tool_choice=ToolChoice.auto('foreground'))
    foreground = replace(request, purpose='auxiliary', prompt=CacheStructuredPrompt('稳定前缀', ''))
    generate_auxiliary_model_response(foreground)
    response = budget.generate_bounded_compact_response(request)
    assert response.text and len(payloads) == 2
    before, after = payloads
    from agent_py_agent.agent.agent_core.model.call_runtime import (
        compact_summary_output_reserve_tokens,
    )

    assert before[output_key] == normal_cap and after[output_key] == compact_summary_output_reserve_tokens(agent)
    assert backend.max_tokens == normal_cap
    assert after['tools'] == before['tools'] and after['tool_choice'] == before['tool_choice']
    assert after.get('instructions') == before.get('instructions')
    assert after[sequence_key][:len(before[sequence_key])] == before[sequence_key]
    assert after[sequence_key][-1]['role'] == 'user'


def _force_task_index_rebuild(storage):
    # 故障交错需要强制重建，即使旧库仍标记为 complete。
    from agent_py_agent.agent.conversation import store_wake_publication as publication

    with publication._publication_guard(storage.root, blocking=True), publication._task_index_guard(storage, exclusive=True):
        publication._rebuild_task_index_locked(storage)
