# LLM: 只在 pytest 临时 owner 内验收账本真实落盘、边界和聚合，不修改生产 owner。
# 模块用途: 覆盖工具遥测与任务调用详情的持久化合同。
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.model import call_runtime
from agent_py_agent.agent.contracts.model_call_ledger import ModelCallLedger, ModelCallLedgerContext
from agent_py_agent.agent.observability import task_call_inspector as inspector_module
from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector, TaskCallRecord
from agent_py_agent.agent.observability.telemetry_ledger import ToolTelemetryLedger


# LLM: 读投影按来源分片，活动遥测卷的追加见证与检查点位于该来源分片库内。
# 函数用途: 返回活动遥测卷的派生分片路径。
def _telemetry_shard(home):
    from agent_py_agent.agent.local_storage.owner_read_index import OwnerReadIndex

    sid = OwnerReadIndex(home)._source_id('telemetry', ('data', 'telemetry', 'tool_calls.jsonl'))
    return home / 'cache' / 'owner_read_index' / (sid + '.v2.sqlite3')


# LLM: 创建确定时间的普通工具调用，方便复算过滤和分位。
# 函数用途: 提供不含真实凭据的记录输入。
def call(index=0, **changes):
    return dict(call_id=f"c{index}", tool_name="read", task_id="t1", started_at=10 + index,
                ended_at=10.1 + index, **changes)


# LLM: 非哈希状态与超范围整数在writer写前拒绝，错误必须是领域ValueError。
# 函数用途: 保护SQLite整数域且不留下毒化后续读取的记录。
@pytest.mark.parametrize('changes', [{'status': []}, {'output_bytes': 2**63}, {'output_bytes': 10**400}])
def test_r1_writer_type_and_integer_range(tmp_path, changes):
    ledger = ToolTelemetryLedger(tmp_path)
    with pytest.raises(ValueError):
        ledger.record_tool_call(call(**changes))
    assert ledger.query_tool_calls() == []


# LLM: 正常writer追加有准确前后来源stamp见证，不应每次从零读完整历史。
# 函数用途: 验证新建账本实例在紧缩预算下完成可信增量。
def test_r1_writer_append_uses_delta_budget(tmp_path, monkeypatch):
    from agent_py_agent.agent.local_storage import owner_read_index as module

    ledger = ToolTelemetryLedger(tmp_path)
    for number in range(100):
        ledger.record_tool_call(call(number))
    assert ledger.query_tool_calls_page()['coverage']['status'] == 'complete'
    ledger.record_tool_call(call(100))
    original = module._Budget
    # LLM: 只收紧真实读取预算，不能伪造前缀证明或query结果。
    # 函数用途: 将一次操作最多读取量约束为一条增量记录附近。
    def tight(*args, **kwargs):
        return original(max_bytes=1024)

    monkeypatch.setattr(module, '_Budget', tight)
    reopened = ToolTelemetryLedger(tmp_path)
    page = reopened.query_tool_calls_page(limit=1, cursor=100)
    assert page['coverage']['status'] == 'complete', page['coverage']
    assert page['rows'][0]['call_id'] == 'c100' and page['total_count'] == 101


# LLM: 公开分页接收签名seek游标，固定view不能混入后续追加。
# 函数用途: 对照遥测新seek入口与旧偏移入口。
def test_r1_telemetry_keyset_page(tmp_path):
    ledger = ToolTelemetryLedger(tmp_path)
    for number in range(5):
        ledger.record_tool_call(call(number))
    first = ledger.query_tool_calls_page(limit=2)
    ledger.record_tool_call(call(5))
    second = ledger.query_tool_calls_page(limit=2, view=first['view'], after_cursor=first['next_cursor'])
    assert second['rows'] == ledger.query_tool_calls_page(limit=2, cursor=2, view=first['view'])['rows']
    assert second['total_count'] == 5


# LLM: 未见证的手工追加迫使逐块证明，真实公开入口每次新建ledger仍须能推进完成。
# 函数用途: 覆盖请求生命周期中的紧缩预算恢复活性。
def test_r1_new_ledger_requests_finish_unwitnessed_prefix(tmp_path, monkeypatch):
    import json

    from agent_py_agent.agent.local_storage import owner_read_index as module

    ledger = ToolTelemetryLedger(tmp_path)
    for number in range(30):
        ledger.record_tool_call(call(number))
    assert ledger.query_tool_calls_page()['coverage']['status'] == 'complete'
    path = tmp_path / 'data/telemetry/tool_calls.jsonl'
    record = ledger.get_tool_call('c0')
    with path.open('a') as stream:
        stream.write(json.dumps({**record, 'call_id': 'manual'}) + '\n')
    original = module._Budget
    # LLM: 不改解析器或来源证明，只收紧实际每请求读取预算。
    # 函数用途: 使前缀复核必须跨多次真实请求。
    def tight(*args, **kwargs):
        return original(max_bytes=1024)

    monkeypatch.setattr(module, '_Budget', tight)
    for _ in range(40):
        page = ToolTelemetryLedger(tmp_path).query_tool_calls_page(limit=1, cursor=30)
        if page['coverage']['status'] == 'complete':
            break
    assert page['coverage']['status'] == 'complete', page['coverage']
    assert page['rows'][0]['call_id'] == 'manual' and page['total_count'] == 31


# LLM: 写进程与读进程隔离，内存见证不可用时只能依赖精确绑定的SQLite持久见证。
# 函数用途: 验证正常writer跨进程追加仍只读增量字节。
def test_r1_durable_append_witness_supports_cold_reader(tmp_path, monkeypatch):
    import subprocess
    import sys

    from agent_py_agent.agent.local_storage import owner_read_index as module

    ledger = ToolTelemetryLedger(tmp_path)
    for number in range(100):
        ledger.record_tool_call(call(number))
    assert ledger.query_tool_calls_page()['total_count'] == 100
    code = '''import sys
from agent_py_agent.agent.observability.telemetry_ledger import ToolTelemetryLedger
ToolTelemetryLedger(sys.argv[1]).record_tool_call(dict(call_id='child',tool_name='read'))
'''
    subprocess.run([sys.executable, '-B', '-c', code, str(tmp_path)], check=True, timeout=30)
    with module._PROCESS_MEMO_LOCK:
        module._PROCESS_APPENDS.clear()
        module._PROCESS_MEMOS.clear()
    original = module._Budget
    # LLM: 不跳过任何路径验证，只限制读者的真实字节预算以暴露历史重扫。
    # 函数用途: 为冷读创建一条增量记录级别的预算。
    def tight(*args, **kwargs):
        return original(max_bytes=1024)

    monkeypatch.setattr(module, '_Budget', tight)
    page = ToolTelemetryLedger(tmp_path).query_tool_calls_page(limit=1, cursor=100)
    assert page['coverage']['status'] == 'complete', page['coverage']
    assert page['rows'][0]['call_id'] == 'child' and page['total_count'] == 101


# LLM: 多次正常追加每次只准读新增字节，不能由单次小样本通过掩盖再次全前缀读取。
# 函数用途: 计量真实读取偏移并检查writer后前缀改写不会被持久见证漏掉。
def test_r1_repeated_append_io_and_rewrite_breaks_witness(tmp_path, monkeypatch):
    from agent_py_agent.agent.local_storage import owner_read_index as module

    ledger = ToolTelemetryLedger(tmp_path)
    for number in range(100):
        ledger.record_tool_call(call(number))
    first = ledger.query_tool_calls_page()
    path = tmp_path / 'data/telemetry/tool_calls.jsonl'
    reads, original, phase = [], module.os.pread, ['writer']
    source_identity = (path.stat().st_dev, path.stat().st_ino)
    # 直接旁听pread，写端自行读取也必须计入预算。
    def observe(descriptor, maximum, offset):
        raw = original(descriptor, maximum, offset)
        info = module.os.fstat(descriptor)
        side = phase[0] if (info.st_dev, info.st_ino) == source_identity else 'metadata'
        reads.append((side, offset, len(raw)))
        return raw

    monkeypatch.setattr(module.os, 'pread', observe)
    for number in range(100, 104):
        prior = path.stat().st_size
        reads.clear()
        phase[0] = 'writer'
        ledger.record_tool_call(call(number))
        phase[0] = 'reader'
        page = ToolTelemetryLedger(tmp_path).query_tool_calls_page(limit=1, cursor=number)
        assert page['coverage']['status'] == 'complete'
        reader_offsets = [offset for side, offset, size in reads if side == 'reader' and size]
        assert reader_offsets and min(reader_offsets) >= prior
        assert sum(size for side, _, size in reads if side != 'writer') <= 20 * 1024, reads
        # 旧前缀不超过2 MiB时writer只整读一遍追加后文件，核验全部锚点。
        assert sum(size for side, _, size in reads if side == 'writer') == path.stat().st_size, reads
    path.write_bytes(path.read_bytes().replace(b'"c0"', b'"cX"', 1))
    ledger.record_tool_call(call(104))
    changed = ToolTelemetryLedger(tmp_path).query_tool_calls_page(limit=1)
    assert changed['coverage']['status'] == 'complete'
    assert changed['view']['generation'] != first['view']['generation']
    assert changed['rows'][0]['call_id'] == 'cX'


# LLM: 仅在临时 owner 的真实账本核验显式筛选，未知关键字不能改变查询身份。
# 函数用途: 验证分页过滤、返回合同和错误参数拒绝。
def test_r2_telemetry_page_explicit_filters_and_unknown_rejection(tmp_path):
    import inspect

    ledger = ToolTelemetryLedger(tmp_path, owner_id='one')
    selected = {**call(0), 'run_id': 'run', 'workflow_run_id': 'flow', 'duration_ms': 25}
    ledger.record_tool_call(selected)
    ledger.record_tool_call({**call(1), 'run_id': 'other', 'status': 'error', 'duration_ms': 5})
    ToolTelemetryLedger(tmp_path, owner_id='two').record_tool_call({**selected, 'call_id': 'foreign'})
    page = ledger.query_tool_calls_page(task_id='t1', run_id='run', workflow_run_id='flow',
                                        tool_name='read', status='ok', min_duration_ms=25,
                                        since=10, until=10)
    assert [row['call_id'] for row in page['rows']] == ['c0']
    assert page['total_count'] == 1 and page['coverage']['status'] == 'complete'
    assert set(page) == {'rows', 'total_count', 'coverage', 'next_cursor', 'view'}
    for key, value in {'task_id': 'missing', 'run_id': 'missing', 'workflow_run_id': 'missing',
                       'tool_name': 'missing', 'status': 'timeout', 'min_duration_ms': 1000,
                       'since': 20, 'until': 1}.items():
        assert ledger.query_tool_calls_page(view=page['view'], **{key: value})['rows'] == []
    assert ledger.query_tool_calls_page(view=page['view'], task_id='', run_id=None)['total_count'] == 2
    for query in (ledger.query_tool_calls_page, ledger.query_tool_calls):
        with pytest.raises(TypeError, match='unexpected keyword argument'):
            query(owner_id='two')
        with pytest.raises(TypeError, match='unexpected keyword argument'):
            query(tool_nmae='read')
    signature = inspect.signature(ToolTelemetryLedger.query_tool_calls_page)
    assert signature.return_annotation is not inspect.Signature.empty
    assert all(parameter.annotation is not inspect.Parameter.empty
               and parameter.kind not in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD)
               for name, parameter in signature.parameters.items() if name != 'self')


# LLM: 构造与空查询不应写 owner 数据。
# 函数用途: 验证空账本是只读的。
def test_empty_is_read_only(tmp_path):
    ledger = ToolTelemetryLedger(tmp_path, owner_id="one")
    assert ledger.query_tool_calls() == []
    assert ledger.get_tool_call("missing") is None
    assert not (tmp_path / "data").exists()


# LLM: 实际文件中的参数必须已脱敏，返回对象不得修改原输入。
# 函数用途: 检查嵌套脱敏、时长和重新打开后的查询。
def test_roundtrip_redaction(tmp_path):
    ledger = ToolTelemetryLedger(tmp_path, owner_id="one")
    args = {"Authorization": "private", "nested": [{"apiKey": "private", "refresh_token": "private"}], "text": "x" * 900}
    row = ledger.record_tool_call(call(args_summary=args))
    assert row.duration_ms == 100
    assert row.owner_id == "one"
    text = (tmp_path / "data/telemetry/tool_calls.jsonl").read_text()
    assert "private" not in text
    assert args["Authorization"] == "private"
    assert len(row.args_summary["text"]) <= 200
    assert ToolTelemetryLedger(tmp_path, owner_id="one").get_tool_call("c0") == row.to_dict()


# LLM: 查询以 started_at 闭区间过滤，cursor 为匹配结果的偏移。
# 函数用途: 验证分页、筛选与统计数值。
def test_filters_and_statistics(tmp_path):
    ledger = ToolTelemetryLedger(tmp_path)
    for i, status in enumerate(["ok", "error", "denied", "timeout"]):
        ledger.record_tool_call(call(i, status=status, duration_ms=(i + 1) * 10, error_code="E" if i else ""))
    assert len(ledger.query_tool_calls(task_id="t1", since=11, until=12)) == 2
    assert ledger.query_tool_calls(limit=1, cursor=2)[0]["call_id"] == "c2"
    assert len(ledger.query_tool_calls(min_duration_ms=30)) == 2
    assert len(ledger.query_tool_calls(status="ok", tool_name="read")) == 1
    assert ledger.query_tool_calls(run_id="other", workflow_run_id="other") == []
    stats = ledger.aggregate_tool_stats()["tools"]["read"]
    assert (stats["calls"], stats["succeeded"], stats["failed"]) == (4, 1, 3)
    assert stats["success_rate"] == .25
    assert [stats[k] for k in ("avg_duration_ms", "max_duration_ms")] == [25, 40]
    # 分位来自 1% 相对误差的按日对数分桶（逐工具标记近似）；均值与最大值仍精确。
    assert stats["percentiles_approximate"] is True
    assert abs(stats["p50_duration_ms"] - 20) <= .01 * 20 and abs(stats["p95_duration_ms"] - 40) <= .01 * 40
    assert stats["error_codes"] == {"E": 3}
    assert ledger.aggregate_tool_stats(since=50)["total_calls"] == 0


# LLM: 结构化状态和 owner 冲突必须在写前拒绝。
# 函数用途: 拒绝非法记录且不留下账本。
@pytest.mark.parametrize("changes", [{"status": "success"}, {"duration_ms": float("nan")}, {"owner_id": "other"}, {"output_bytes": -1}])
def test_invalid_record(tmp_path, changes):
    ledger = ToolTelemetryLedger(tmp_path, owner_id="one")
    with pytest.raises(ValueError):
        ledger.record_tool_call(call(**changes))
    assert ledger.query_tool_calls() == []


# LLM: 不允许遥测父目录指向 owner 之外。
# 函数用途: 验证 no-follow 子链约束。
def test_symlink_refused(tmp_path):
    home, outside = tmp_path / "home", tmp_path / "outside"
    home.mkdir()
    outside.mkdir()
    (home / "data").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        ToolTelemetryLedger(home).record_tool_call(call())
    assert list(outside.iterdir()) == []


# LLM: 多实例写同一文件必须由领域锁串行，不丢失或拼接行。
# 函数用途: 实测线程并发追加。
def test_parallel_writers(tmp_path):
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda i: ToolTelemetryLedger(tmp_path).record_tool_call(call(i)), range(32)))
    assert len(ToolTelemetryLedger(tmp_path).query_tool_calls()) == 32


# LLM: 从公开接口验证任务写入、模型轮次和跨页工具明细，公共类型导入集中在模块头。
# 函数用途: 测试任务完整生命周期。
def test_task_lifecycle_and_timeline(tmp_path):
    inspector = TaskCallInspector(tmp_path, owner_id="one")
    assert inspector.list_task_calls() == []
    assert inspector.get_task_call_detail("t1") is None
    assert not (tmp_path / "data").exists()
    inspector.upsert_task_call(dict(task_id="t1", started_at=10, title="任务", runs=[dict(run_id="r1", parent_run_id="", role="main", model_name="m", status="running", duration_ms=5)]))
    inspector.append_round("t1", dict(duration_ms=100, prompt_tokens=10, completion_tokens=3, cached_tokens=4, tool_call_ids=["c0"]))
    ledger = ToolTelemetryLedger(tmp_path, owner_id="one")
    for i in range(105):
        ledger.record_tool_call(call(i))
    inspector.complete_task_call("t1", "succeeded", ended_at=20)
    detail = inspector.get_task_call_detail("t1", ledger)
    assert detail["status"] == "succeeded"
    assert detail["duration_ms"] == 10000
    assert detail["token_usage"] == dict(prompt_tokens=10, completion_tokens=3, cached_tokens=4, total_tokens=13)
    assert len(detail["tool_calls"]) == 105
    assert detail["runs"][0]["model_name"] == "m"
    assert inspector.list_task_calls(status="succeeded", since=10, until=10)[0]["task_id"] == "t1"
    inspector.upsert_task_call(dict(task_id="t1", title="更新"))
    assert len(inspector.list_task_calls()) == 1
    assert len(inspector.get_task_call_detail("t1")["rounds"]) == 1


# LLM: 路径输入与 owner 冲突不得产生越界文件。
# 函数用途: 验证任务查询和写入的身份边界。
@pytest.mark.parametrize("task_id", ["../escape", "/tmp/escape", "a/b", "a\\b", "..", ""])
def test_task_path_rejection(tmp_path, task_id):
    inspector = TaskCallInspector(tmp_path, owner_id="one")
    with pytest.raises(ValueError):
        inspector.upsert_task_call(dict(task_id=task_id))
    with pytest.raises(ValueError):
        inspector.get_task_call_detail(task_id)


# LLM: 任务 JSON 是权威，索引丢失或陈旧不能导致任务丢失。
# 函数用途: 验证重启、索引修复以及多实例并发追加。
def test_task_restart_index_and_concurrent_rounds(tmp_path):
    inspector = TaskCallInspector(tmp_path, owner_id="one")
    inspector.upsert_task_call(dict(task_id="t1", started_at=10))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: TaskCallInspector(tmp_path, owner_id="one").append_round("t1", dict(round_id=i, prompt_tokens=2, completion_tokens=1)), range(12)))
    index = tmp_path / "data/telemetry/task_calls_index.jsonl"
    index.write_text("")
    reopened = TaskCallInspector(tmp_path, owner_id="one")
    assert len(reopened.list_task_calls()) == 1
    assert reopened.get_task_call_detail("t1")["token_usage"]["total_tokens"] == 36
    reopened.complete_task_call("t1", "failed", ended_at=11)
    assert '"task_id": "t1"' in index.read_text()
    with pytest.raises(ValueError):
        reopened.upsert_task_call(dict(task_id="t1", owner_id="other"))
    with pytest.raises(ValueError):
        reopened.get_task_call_detail("t1", ToolTelemetryLedger(tmp_path / "other"))


# LLM: 使用独立 Python 子进程写同一临时 owner，测系统锁而不只测线程锁。
# 函数用途: 验证多进程调用记录不丢失。
def test_process_writers(tmp_path):
    import subprocess
    import sys
    code = """import sys
from agent_py_agent.agent.observability.telemetry_ledger import ToolTelemetryLedger
ledger = ToolTelemetryLedger(sys.argv[1])
for i in range(10):
    ledger.record_tool_call(dict(call_id=sys.argv[2]+str(i), tool_name='read'))
"""
    processes = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path), str(i)]) for i in range(3)]
    assert [p.wait(timeout=30) for p in processes] == [0, 0, 0]
    rows = ToolTelemetryLedger(tmp_path).query_tool_calls()
    assert len({r["call_id"] for r in rows}) == 30


# LLM: 文件破损不得在统计中被静默跳过。
# 函数用途: 检查损坏账本显式报错。
def test_corrupt_ledger_not_silently_skipped(tmp_path):
    ledger = ToolTelemetryLedger(tmp_path)
    ledger.record_tool_call(call())
    with (tmp_path / "data/telemetry/tool_calls.jsonl").open("a") as stream:
        stream.write("broken\n")
    with pytest.raises(ValueError):
        ledger.aggregate_tool_stats()


# LLM: 记录为 dataclass 输入时不得在规范化过程中修改调用方对象。
# 函数用途: 检查输入独立性及所有关联字段。
def test_dataclass_input_and_associations(tmp_path):
    from agent_py_agent.agent.observability.telemetry_ledger import ToolCallRecord
    original = ToolCallRecord("d", "write", run_id="run", parent_run_id="parent", root_run_id="root", workflow_run_id="flow", step_id="step", args_summary={"cookie": "private"})
    ledger = ToolTelemetryLedger(tmp_path, owner_id="one")
    ledger.record_tool_call(original)
    assert original.owner_id == ""
    assert original.args_summary["cookie"] == "private"
    row = ledger.query_tool_calls(run_id="run", workflow_run_id="flow")[0]
    assert (row["parent_run_id"], row["root_run_id"], row["step_id"]) == ("parent", "root", "step")


# LLM: 状态、来源、token异常不得覆盖已有任务的合法快照。
# 函数用途: 验证非法任务更新的原子拒绝。
@pytest.mark.parametrize("change", [{"status": "ok"}, {"trigger_kind": "unknown"}, {"token_usage": {"prompt_tokens": -1}}, {"ended_at": 9}, {"runs": {}}])
def test_task_invalid_update(tmp_path, change):
    inspector = TaskCallInspector(tmp_path)
    inspector.upsert_task_call(dict(task_id="t1", started_at=10))
    before = inspector.get_task_call_detail("t1")
    with pytest.raises(ValueError):
        inspector.upsert_task_call({"task_id": "t1", **change})
    assert inspector.get_task_call_detail("t1") == before


# LLM: 四类触发源使用相同存储与过滤合同，引用列表不能丢失。
# 函数用途: 检查所有触发类型、资产和任务分页。
def test_trigger_assets_and_task_pages(tmp_path):
    inspector = TaskCallInspector(tmp_path)
    for i, kind in enumerate(["interactive", "monitor", "workflow", "plugin_api"]):
        inspector.upsert_task_call(TaskCallRecord(str(i), trigger_kind=kind, started_at=i, mounted_assets={"monitor_id": "m", "workflow_id": "w", "script_ids": ["s"], "skill_ids": ["k"]}, artifacts=["artifact://test"]))
    assert [r["task_id"] for r in inspector.list_task_calls(limit=2, cursor=1)] == ["1", "2"]
    assert inspector.list_task_calls(trigger_kind="plugin_api")[0]["task_id"] == "3"
    detail = inspector.get_task_call_detail("2")
    assert detail["mounted_assets"]["skill_ids"] == ["k"]
    assert detail["artifacts"] == ["artifact://test"]


# LLM: 目标叶子或父链软链接不能越界读写。
# 函数用途: 检查任务叶子链接拒绝。
def test_task_symlink_leaf(tmp_path):
    inspector = TaskCallInspector(tmp_path)
    inspector.upsert_task_call(dict(task_id="t1"))
    external = tmp_path / "outside.json"
    external.write_text("untouched")
    (tmp_path / "data/telemetry/task_calls").mkdir()
    (tmp_path / "data/telemetry/task_calls/t2.json").symlink_to(external)
    with pytest.raises(OSError):
        inspector.upsert_task_call(dict(task_id="t2"))
    assert external.read_text() == "untouched"


# LLM: 全是假凭据；同时检查返回值和磁盘，避免只在展示层遮蔽。
# 函数用途: 验证命令内秘密与 Token 计数的差别处理。
def test_embedded_secrets_and_numeric_token_counts(tmp_path):
    secrets = ["dummy-password", "dummy-url-pass", "dummy-bearer", "sk-" + "dummykey123456", "dummy-cookie"]
    command = f"curl --password={secrets[0]} https://u:{secrets[1]}@host/api -H 'Authorization: Bearer {secrets[2]}'"
    args = dict(command=command, nested=[{"text": secrets[3]}, {"text": "Cookie: sid=" + secrets[4]}],
                max_tokens=4096, input_tokens=20, output_tokens=3, token=42)
    row = ToolTelemetryLedger(tmp_path).record_tool_call(call(args_summary=args))
    text = (tmp_path / "data/telemetry/tool_calls.jsonl").read_text()
    assert all(secret not in text for secret in secrets)
    assert [row.args_summary[k] for k in ("max_tokens", "input_tokens", "output_tokens")] == [4096, 20, 3]
    assert row.args_summary["token"] == "[REDACTED]"
    assert args["command"] == command


# LLM: 保存和追加轮次必须使用同一脱敏出口，计数不受影响。
# 函数用途: 验证任务各嵌套字段在真实文件中不泄露秘密。
def _persisted_task_bytes(owner):
    from agent_py_agent.agent.observability.task_call_retention import _decode_frame

    bodies = [
        _decode_frame(line)[1]
        for segment in (owner / 'data/telemetry/task_calls_segments').glob('*.jsonl')
        for line in segment.read_bytes().splitlines(keepends=True)
    ]
    assert bodies
    return b'\n'.join(bodies)


def test_task_recursive_persistence_redaction(tmp_path):
    inspector = TaskCallInspector(tmp_path)
    secret = "dummy-task-secret"
    payload = dict(task_id="redact", runs=[{"password": secret}], rounds=[{"note": "secret=" + secret}],
                   mounted_assets={"config": {"api_key": secret}}, artifacts=["https://u:" + secret + "@host"])
    inspector.upsert_task_call(payload)
    inspector.append_round("redact", {"note": "Authorization: Bearer " + secret, "prompt_tokens": 9})
    assert secret.encode() not in _persisted_task_bytes(tmp_path)
    assert inspector.get_task_call_detail("redact")["token_usage"]["total_tokens"] == 9
    assert payload["runs"][0]["password"] == secret


# LLM: 目标正文目前不在记录模型里；先用字段合同断言避免把 TypeError 当复现。
# 函数用途: 验证 goal 被接受并在持久化之前脱敏。
def test_task_goal_is_supported_and_redacted(tmp_path):
    assert "goal" in TaskCallRecord.__dataclass_fields__
    secret = "dummy-goal-secret"
    inspector = TaskCallInspector(tmp_path)
    row = inspector.upsert_task_call(dict(task_id="goal", goal="password=" + secret))
    assert secret not in row["goal"]
    assert secret.encode() not in _persisted_task_bytes(tmp_path)


# LLM: 无显式任务写入时也要从工具账本发现任务，并保留树身份与资产去重。
# 函数用途: 验证只读自动合成、过滤、时间、状态与统计。
def test_auto_task_from_ledger(tmp_path):
    ledger = ToolTelemetryLedger(tmp_path, owner_id="one")
    for i, tool in enumerate(("scripts", "workflows", "skill_search", "schedule")):
        ledger.record_tool_call(dict(call_id=str(i), tool_name=tool, task_id="task_auto_1", run_id="child",
                                     parent_run_id="parent", root_run_id="root", started_at=10+i, ended_at=11+i,
                                     status="error" if i == 3 else "ok", args_summary=dict(script_id="s", workflow_id="w", skill_id="k", job_id="j")))
    inspector = TaskCallInspector(tmp_path, owner_id="one")
    rows = inspector.list_task_calls(status="failed", since=10, until=10)
    assert len(rows) == 1
    detail = inspector.get_task_call_detail("task_auto_1")
    assert (detail["owner_id"], detail["started_at"], detail["ended_at"], detail["duration_ms"]) == ("one", 10, 14, 4000)
    assert detail["root_run_id"] == "root"
    assert len(detail["runs"]) == 1
    assert detail["runs"][0]["parent_run_id"] == "parent"
    assert len(detail["tool_calls"]) == detail["tool_summary"]["total_calls"] == 4
    assert detail["tool_summary"]["tools"]["schedule"]["failed"] == 1
    assert detail["mounted_assets"] == dict(script_ids=["s"], workflow_ids=["w"], skill_ids=["k"], monitor_ids=["j"])
    assert not (tmp_path / "data/telemetry/task_calls").exists()
    assert inspector.get_task_call_detail("missing") is None


# LLM: 明确记录的终态、模型和轮次优先；账本只补新节点、树关系和资产。
# 函数用途: 验证合并去重、只读与 owner 隔离。
def test_persisted_task_merges_live_runs_and_assets(tmp_path):
    inspector = TaskCallInspector(tmp_path, owner_id="one")
    inspector.upsert_task_call(dict(task_id="t1", status="paused", runs=[dict(run_id="root", model_name="model")], mounted_assets={"script_ids": ["old"]}))
    ledger = ToolTelemetryLedger(tmp_path, owner_id="one")
    for i, run in enumerate(("root", "child", "child")):
        ledger.record_tool_call(dict(call_id=str(i), tool_name="scripts", task_id="t1", run_id=run,
                                     root_run_id="root", parent_run_id="root" if run == "child" else "", args_summary={"script_id": "new"}))
    ToolTelemetryLedger(tmp_path, owner_id="other").record_tool_call(dict(call_id="foreign", tool_name="read", task_id="foreign"))
    rows = inspector.list_task_calls()
    assert len(rows) == 1
    assert {r["run_id"] for r in rows[0]["runs"]} == {"root", "child"}
    detail = inspector.get_task_call_detail("t1")
    assert detail["status"] == "paused"
    assert detail["runs"][0]["model_name"] == "model"
    assert detail["mounted_assets"]["script_ids"] == ["old", "new"]
    assert len(detail["runs"]) == 2


# LLM: 故障注入只替换遥测边界，证据仓库和脏标记使用真实实现。
# 函数用途: 验证任意遥测异常不会中断证据登记或写后过期。
@pytest.mark.parametrize("error", [OSError, KeyError, Exception])
def test_telemetry_failure_does_not_break_verification(tmp_path, monkeypatch, error):
    from test_verification_runtime import _agent, _call, _success

    from agent_py_agent.agent.verification import runtime
    from agent_py_agent.agent.verification.repository import (
        VerificationContext,
        VerificationEvidenceRepository,
    )
    agent, project, home = _agent(tmp_path)

    # LLM: 注入不同异常类别，不替换主链的任何行为。
    # 函数用途: 模拟遥测写入失败。
    def fail(*args):
        raise error("telemetry unavailable")

    monkeypatch.setattr(runtime, "_record_tool_telemetry", fail)
    test_call = _call("run_command", {"command": "pytest -q", "working_dir": str(project)})
    result = runtime.record_tool_verification(agent, test_call, _success(test_call, "1 passed", {"process": {"status": "exited", "return_code": 0}}))
    assert result.metadata.get("handler_details", {}).get("verification_evidence", {}).get("status") == "passed"
    write_call = _call("edit_file", {"path": str(project / "app.py")})
    result = runtime.record_tool_verification(agent, write_call, _success(write_call, "edited", {}))
    assert result.metadata["handler_details"]["verification_state"][0]["status"] == "stale"
    assert VerificationEvidenceRepository(home).status(VerificationContext("providers/feishu/users/owner-a", "thread-1", "root-task"), root=project)["status"] == "stale"


# LLM: 公共入口必须在附加验证元数据后仍记遥测，并保留当前代理作用域身份。
# 函数用途: 验证真实公共出口生成可自动发现的任务树。
def test_runtime_telemetry_tree_identity(tmp_path):
    from types import SimpleNamespace

    from test_verification_runtime import _agent, _call, _success

    from agent_py_agent.agent.verification.runtime import record_tool_verification
    agent, project, home = _agent(tmp_path)
    home.mkdir()
    agent._current_run_scope = SimpleNamespace(run_id="child-run", parent_run_id="parent", root_run_id="root")
    tool_call = _call("run_command", {"command": "pytest -q", "working_dir": str(project)})
    result = record_tool_verification(agent, tool_call, _success(tool_call, "1 passed", {"process": {"status": "exited", "return_code": 0}}))
    assert "verification_evidence" in result.metadata["handler_details"]
    row = ToolTelemetryLedger(home).get_tool_call("call-1")
    assert (row["parent_run_id"], row["root_run_id"]) == ("parent", "root")
    detail = TaskCallInspector(home, owner_id="providers/feishu/users/owner-a").get_task_call_detail("root-task")
    assert detail is not None and detail["tool_summary"]["total_calls"] == 1


# LLM: 在临时目录写合法批量夹具，跨过真实账本分页上限；不使用假查询接口。
# 函数用途: 验证超过一万条后新增任务与末页调用不丢失。
def test_auto_tasks_beyond_ledger_page(tmp_path):
    import json

    ledger = ToolTelemetryLedger(tmp_path, owner_id="one")
    sample = ledger.record_tool_call(call()).to_dict()
    path = tmp_path / "data/telemetry/tool_calls.jsonl"
    with path.open("w") as stream:
        for i in range(10001):
            stream.write(json.dumps({**sample, "call_id": str(i), "task_id": "last" if i == 10000 else "t1"}) + "\n")
    inspector = TaskCallInspector(tmp_path, owner_id="one")
    assert {r["task_id"] for r in inspector.list_task_calls()} == {"t1", "last"}
    assert inspector.get_task_call_detail("last")["tool_summary"]["total_calls"] == 1
    assert len(inspector.get_task_call_detail("t1")["tool_calls"]) == 10000


# LLM: 从公共工具出口写账再通过 Inspector 读取，断言资产与字典作用域的最终投影。
# 函数用途: 验证四类资产工具的真实接线。
@pytest.mark.parametrize("tool,key,plural", [("scripts", "script_id", "script_ids"), ("workflows", "workflow_id", "workflow_ids"), ("skill_search", "skill_id", "skill_ids"), ("schedule", "job_id", "monitor_ids")])
def test_runtime_asset_references(tmp_path, tool, key, plural):
    from test_verification_runtime import _agent, _call, _success

    from agent_py_agent.agent.verification.runtime import record_tool_verification
    agent, _, home = _agent(tmp_path)
    home.mkdir()
    agent._current_run_scope = {"root_run_id": "root", "parent_run_id": "parent"}
    tool_call = _call(tool, {key: "asset"})
    record_tool_verification(agent, tool_call, _success(tool_call, "ok", {}))
    detail = TaskCallInspector(home, owner_id="providers/feishu/users/owner-a").get_task_call_detail("root-task")
    assert detail["mounted_assets"][plural] == ["asset"]
    assert detail["runs"][0]["parent_run_id"] == "parent"


# LLM: 账本身份不是文件路径；详情查询不得读取同名越界文件。
# 函数用途: 验证非文件名任务身份仍可从账本自动发现。
@pytest.mark.parametrize("task_id", ["task/a", "任务甲", "task-path:123", "../outside"])
def test_auto_task_opaque_identity(tmp_path, task_id):
    ledger = ToolTelemetryLedger(tmp_path)
    ledger.record_tool_call(dict(call_id="opaque", tool_name="read", task_id=task_id))
    inspector = TaskCallInspector(tmp_path)
    assert inspector.list_task_calls()[0]["task_id"] == task_id
    try:
        detail = inspector.get_task_call_detail(task_id)
    except ValueError:
        detail = None
    assert detail is not None
    assert detail["tool_summary"]["total_calls"] == 1
    assert not (tmp_path / "data/telemetry/task_calls").exists()


# LLM: 明确写入的状态继续优先，空时间和工具推导字段须用当前账本补齐。
# 函数用途: 验证旧观测及空占位不会压住新的调用事实。
@pytest.mark.parametrize("node", [dict(run_id="r", ended_at=0, duration_ms=0, status="paused"), dict(run_id="r", ended_at=1, duration_ms=1, status="succeeded", status_source="tool_calls")])
def test_live_run_refreshes_observed_and_empty_fields(tmp_path, node):
    inspector = TaskCallInspector(tmp_path)
    inspector.upsert_task_call(dict(task_id="t1", runs=[node]))
    ToolTelemetryLedger(tmp_path).record_tool_call(dict(call_id="run", tool_name="read", task_id="t1", run_id="r", started_at=10, ended_at=12, status="error"))
    run = inspector.get_task_call_detail("t1")["runs"][0]
    assert (run["ended_at"], run["duration_ms"]) == (12, 2000)
    assert run["status"] == ("failed" if node.get("status_source") == "tool_calls" else "paused")


# LLM: 一个节点的父根链必须来自与最终 run_id 一致的宿主作用域，不静默跨身份拼接。
# 函数用途: 验证身份来源冲突时选用匹配的完整父链。
def test_runtime_identity_does_not_mix_different_runs():
    from types import SimpleNamespace

    from agent_py_agent.agent.verification.runtime import _telemetry_identity
    context = SimpleNamespace(run_id="other", parent_run_id="wrong", root_run_id="wrong")
    scope = SimpleNamespace(run_id="child", parent_run_id="parent", root_run_id="root")
    identity = _telemetry_identity(SimpleNamespace(_current_run_scope=scope), context, SimpleNamespace(run_id="child"))
    assert identity == dict(run_id="child", parent_run_id="parent", root_run_id="root")


# LLM: 使用真实调用账本和受控时钟，只替换模型响应；上下文快照不含真实提示词或网络调用。
# 函数用途: 构造可从开始驱动到终态的临时Owner请求。
def _model_request(home):
    clock = [100.0]
    agent = SimpleNamespace(home_paths=_real_home(home),
                            backend=SimpleNamespace(name="test-backend", model_name="test-model", max_tokens=128),
                            config=SimpleNamespace(), _model_call_ledger=ModelCallLedger(context=ModelCallLedgerContext(now=lambda: clock[0])))
    params = SimpleNamespace(task_id="model-task", run_id="child", request_id="request", context_scope="isolated",
                             task_attributes={"conversation_thread_id": "thread"})
    return SimpleNamespace(agent=agent, params=params, prompt="synthetic-prompt-not-persisted", tool_rounds=0), clock


# LLM: 三种真实终态入口共用同一合成响应，不绕过ledger的首终态规则。
# 函数用途: 结束一次请求以验证自动遥测与重放。
def _end_model_call(ledger, call_id, status):
    if status == "finished":
        call_runtime.record_model_call_finished(ledger, call_id, SimpleNamespace(text="synthetic-response-not-persisted",
            usage=dict(prompt_tokens=10, completion_tokens=3, prompt_tokens_details=dict(cached_tokens=4)), stop_reason="end_turn"))
    elif status == "failed":
        call_runtime.record_model_call_failed(ledger, call_id, RuntimeError("synthetic-error-not-persisted"))
    else:
        call_runtime.record_model_call_timeout(ledger, call_runtime.ModelCallTimeoutFacts(call_id, 2, "wall_clock"))


# LLM: 公开开始与三种终态都必须实际写入Inspector，身份只取同run的完整来源，重复终态不多记轮次。
# 函数用途: 验证模型轮次、四种身份来源、累计Token、耗时和隐私边界。
@pytest.mark.parametrize("status", ["finished", "failed", "timed_out"])
@pytest.mark.parametrize("source", ["params", "attrs", "scope", "current", "split-parent", "split-root"])
def test_model_rounds_auto_lifecycle(tmp_path, status, source):
    request, clock = _model_request(tmp_path)
    identity = dict(run_id="child", parent_run_id="parent", root_run_id="root")
    target = {"params": request.params, "attrs": request.params.task_attributes,
              "scope": SimpleNamespace(), "current": SimpleNamespace()}.get(source, request.params)
    if isinstance(target, dict):
        target.update(identity)
    else:
        vars(target).update(identity)
    if source.startswith("split-"):
        setattr(request.params, source.removeprefix("split-") + "_run_id", "")
        request.params.task_attributes.update(identity)
    request.agent._current_run_scope = target if source == "scope" else SimpleNamespace(run_id="foreign", root_run_id="wrong")
    request.agent._current_run_params = target if source == "current" else None
    ledger, call_id, _ = call_runtime.start_model_call_record(request, context_snapshot=SimpleNamespace(current_tokens=17, to_public_dict=lambda: {}))
    metadata = dict(ledger.records()[0].metadata)
    clock[0] += 2
    _end_model_call(ledger, call_id, status)
    _end_model_call(ledger, call_id, "finished")
    detail = inspector_module.TaskCallInspector(tmp_path, owner_id="one").get_task_call_detail("model-task")
    assert detail is not None, "模型调用没有自动写入任务轮次"
    assert detail["root_run_id"] == "root" and detail["thread_id"] == "thread"
    assert len(detail["rounds"]) == len(detail["runs"]) == 1
    row = detail["rounds"][0]
    assert (row["round_id"], row["run_id"], row["parent_run_id"], row["status"]) == (call_id, "child", "parent", status)
    assert (row["model"], row["backend"], row["purpose"], row["duration_ms"]) == ("test-model", "test-backend", "main", 2000)
    assert row["first_token_wait_ms"] is None
    assert detail["token_usage"] == (dict(prompt_tokens=10, completion_tokens=3, cached_tokens=4, total_tokens=13) if status == "finished" else dict(prompt_tokens=17, completion_tokens=0, cached_tokens=0, total_tokens=17))
    assert detail["runs"][0]["parent_run_id"] == "parent" and detail["runs"][0]["root_run_id"] == "root"
    assert ledger.records()[0].metadata == metadata and getattr(ledger, "_telemetry_call_scopes", {}) == {}
    assert "synthetic-" not in _persisted_task_bytes(tmp_path).decode()


# LLM: 注入遥测入口或写入内部故障，真实调用账本始终保持既有返回与终态。
# 函数用途: 验证可选遥测失败不会破坏模型主链。
@pytest.mark.parametrize("point", ["bind_model_call_telemetry", "record_model_call_telemetry", "append_round"])
@pytest.mark.parametrize("status", ["finished", "failed", "timed_out"])
def test_model_rounds_failure_is_optional(tmp_path, monkeypatch, point, status):
    request, _ = _model_request(tmp_path)
    # LLM: 只替换遥测边界，账本开始及终态仍执行真实实现。
    # 函数用途: 注入可选遥测故障。
    def fail(*args, **kwargs):
        raise OSError("synthetic telemetry failure")
    target = inspector_module.TaskCallInspector if point == "append_round" else call_runtime
    assert callable(getattr(target, point, None)), "模型遥测接口尚未接入"
    monkeypatch.setattr(target, point, fail)
    ledger, call_id, estimate = call_runtime.start_model_call_record(request, context_snapshot=SimpleNamespace(current_tokens=17, to_public_dict=lambda: {}))
    _end_model_call(ledger, call_id, status)
    assert estimate is not None and ledger.records()[0].status == status


# LLM: 别名只在规范字段缺失时使用，已有零值和四字段返回合同不能改变。
# 函数用途: 验证Token归一及仅显式允许的任务自动创建。
def test_model_rounds_aliases_and_atomic_create(tmp_path):
    inspector = inspector_module.TaskCallInspector(tmp_path, owner_id="one")
    assert inspector_module._usage(dict(input_tokens=10, output_tokens=3, cached_input_tokens=4)) == dict(prompt_tokens=10, completion_tokens=3, cached_tokens=4, total_tokens=13)
    assert inspector_module._usage(dict(prompt_tokens=0, input_tokens=10))["prompt_tokens"] == 0
    with pytest.raises(KeyError):
        inspector.append_round("new", {})
    inspector.append_round("new", dict(run_id="child", parent_run_id="parent", root_run_id="root", model="m", started_at=10, prompt_tokens=1), create_if_missing=True)
    inspector.append_round("new", dict(run_id="child", prompt_tokens=2), create_if_missing=True)
    detail = inspector.get_task_call_detail("new")
    assert len(detail["runs"]) == 1 and detail["token_usage"]["prompt_tokens"] == 3
    assert detail["runs"][0]["parent_run_id"] == "parent"


# LLM: 同home其他owner合法，owner筛选先于最后身份选择，统计不物化lifetime样本。
# 函数用途: 验证索引接线、重复身份隔离及精确工具分位。
def test_indexed_telemetry_owner_last_wins_and_exact_stats(tmp_path, monkeypatch):
    from agent_py_agent.agent.observability import telemetry_ledger as module

    one = ToolTelemetryLedger(tmp_path, owner_id='one')
    for index, duration in enumerate((10, 20, 30, 40)):
        one.record_tool_call(call(index, duration_ms=duration,
            status='ok' if index == 0 else 'error', error_code='' if index == 0 else 'E'))
    ToolTelemetryLedger(tmp_path, owner_id='other').record_tool_call(call(3, duration_ms=999))

    # LLM: 原始扫描和Python样本聚合被禁止，查询仍执行真实索引。
    # 函数用途: 暴露漏接线入口。
    def forbidden(*args, **kwargs):
        raise AssertionError('legacy JSONL scan or lifetime aggregation')

    monkeypatch.setattr(module, '_entries', forbidden)
    monkeypatch.setattr(module, '_stats', forbidden)
    assert one.get_tool_call('c3')['duration_ms'] == 40
    assert len(one.query_tool_calls()) == 4
    stats = one.aggregate_tool_stats()['tools']['read']
    assert (stats['calls'], stats['succeeded'], stats['failed']) == (4, 1, 3)
    assert stats['success_rate'] == .25
    assert stats['avg_duration_ms'] == 25 and stats['percentiles_approximate'] is True
    assert abs(stats['p50_duration_ms'] - 20) <= .01 * 20 and abs(stats['p95_duration_ms'] - 40) <= .01 * 40
    assert stats['error_codes'] == {'E': 3}


# LLM: 固定through不因追加扩展，limit和无匹配过滤不能掩盖坏尾行。
# 函数用途: 验证固定分页、warm解码复用及损坏后的结构化未知。
def test_indexed_telemetry_fixed_view_and_corrupt_suffix(tmp_path, monkeypatch):
    ledger = ToolTelemetryLedger(tmp_path)
    assert callable(getattr(ledger, 'query_tool_calls_page', None))
    for index in range(20):
        ledger.record_tool_call(call(index))
    first = ledger.query_tool_calls_page(limit=5)
    assert first['coverage']['status'] == 'complete'
    decoded, original = [], ledger._read_index._decode

    # LLM: 不替换来源检查或SQL，仅旁听真实解码。
    # 函数用途: 计量warm路径的旧行解码。
    def observe(*args, **kwargs):
        decoded.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(ledger._read_index, '_decode', observe)
    assert len(ledger.query_tool_calls_page(limit=5, cursor=5, view=first['view'])['rows']) == 5
    assert ledger.get_tool_call('c19')['call_id'] == 'c19'
    assert ledger.aggregate_tool_stats()['total_calls'] == 20
    assert not decoded
    ledger.record_tool_call(call(20))
    second = ledger.query_tool_calls_page(limit=100, cursor=19, view=first['view'])
    assert [row['call_id'] for row in second['rows']] == ['c19']
    assert second['total_count'] == 20 and len(ledger.query_tool_calls()) == 21
    with (tmp_path / 'data/telemetry/tool_calls.jsonl').open('a') as stream:
        stream.write('broken\n')
    report = ledger.query_tool_calls_page(limit=1, task_id='no-match')
    assert report['coverage']['status'] == 'unavailable' and report['total_count'] is None
    with pytest.raises(ValueError) as caught:
        ledger.get_tool_call('missing')
    assert caught.value.coverage['status'] == 'unavailable'


# LLM: 真首次缺源有效零，实际预算部分推进未知，不得为读取修复规范来源。
# 函数用途: 区分空读和不完整投影。
def test_indexed_telemetry_absence_and_partial_are_distinct(tmp_path):
    ledger = ToolTelemetryLedger(tmp_path)
    assert callable(getattr(ledger, 'query_tool_calls_page', None))
    empty = ledger.query_tool_calls_page()
    assert empty['coverage']['status'] == 'complete' and empty['total_count'] == 0
    assert not (tmp_path / 'cache').exists() and not (tmp_path / 'data').exists()
    ledger.record_tool_call(call(0))
    ledger.record_tool_call(call(1))
    view = ledger._read_index.advance('telemetry', ('data', 'telemetry', 'tool_calls.jsonl'), max_rows=1)
    report = ledger.query_tool_calls_page(view=view)
    assert report['coverage']['status'] == 'partial' and report['total_count'] is None


# 固定1024字节一行，批量夹具不经过被测writer，初始化成本不混入追加I/O。
def _large_telemetry_case(home, *, size=8 * 1024 * 1024):
    from agent_py_agent.agent.observability.telemetry_ledger import ToolCallRecord, _encode

    ledger = ToolTelemetryLedger(home)
    ledger.record_tool_call(call(0))
    path = home / 'data/telemetry/tool_calls.jsonl'
    line = _encode(ToolCallRecord('c0', 'read').to_dict()).encode()
    line = b' ' * (1024 - len(line)) + line
    path.write_bytes(line * (size // 1024))
    assert path.stat().st_size == size
    for _ in range(32):
        first = ledger.query_tool_calls_page(limit=1)
        if first['coverage']['status'] == 'complete':
            break
    assert first['coverage']['status'] == 'complete', first['coverage']
    assert first['total_count'] == size // 1024
    return ledger, path, first


# 同时计量writer和冷实例reader的真实pread，不能只看_Budget或累计平均值。
def test_r4_eight_mib_append_writer_and_reader_io_is_bounded(tmp_path, monkeypatch):
    import os

    ledger, path, first = _large_telemetry_case(tmp_path)
    reads, original, phase = [], os.pread, ['writer']
    source_identity = (path.stat().st_dev, path.stat().st_ino)

    def observe(descriptor, maximum, offset):
        raw = original(descriptor, maximum, offset)
        info = os.fstat(descriptor)
        side = phase[0] if (info.st_dev, info.st_ino) == source_identity else 'metadata'
        reads.append((side, offset, len(raw)))
        return raw

    monkeypatch.setattr(os, 'pread', observe)
    for number in range(1, 5):
        prior = path.stat().st_size
        reads.clear()
        phase[0] = 'writer'
        ledger.record_tool_call(call(number))
        delta = path.stat().st_size - prior
        phase[0] = 'reader'
        page = ToolTelemetryLedger(tmp_path).query_tool_calls_page(limit=1, cursor=8191 + number)
        assert page['coverage']['status'] == 'complete', page['coverage']
        assert page['view']['generation'] == first['view']['generation']
        assert page['total_count'] == 8192 + number
        assert page['rows'][0]['call_id'] == f'c{number}'
        assert sum(size for _, _, size in reads) <= 20 * 1024, reads
        assert sum(size for side, _, size in reads if side == 'writer') <= 16 * 1024 + delta
        assert all(offset >= prior for side, offset, size in reads if side == 'reader' and size)


# 先积累未索引追加，再在writer锁内篡改头、中、尾或替换文件。
@pytest.mark.parametrize('damage', ['head', 'indexed_middle', 'indexed_middle_fixed', 'indexed_tail', 'pending_tail', 'replacement'])
def test_r4_append_windows_reject_rewrite_and_replacement(tmp_path, monkeypatch, damage):
    _assert_append_rejects_rewrite(tmp_path, monkeypatch, damage)


@pytest.mark.parametrize('damage,frozen_clock', [('indexed_quarter', False), ('indexed_middle', True),
                                                 ('indexed_quarter', True)])
def test_r5_append_fd_stamp_and_frozen_middle(tmp_path, monkeypatch, damage, frozen_clock):
    _assert_append_rejects_rewrite(tmp_path, monkeypatch, damage, frozen_clock=frozen_clock)


# 追加之后、写后读窗之前的锁内等长改写：旧前缀<=2 MiB时整读核验，任意偏移都撤销见证并换代。
@pytest.mark.parametrize('offset_kib', [0, 256, 300, 512, 1000])
def test_r6_rewrite_between_append_and_witness_read_is_rejected(tmp_path, monkeypatch, offset_kib):
    import sqlite3

    from agent_py_agent.agent.observability import telemetry_ledger as module

    ledger, path, first = _large_telemetry_case(tmp_path, size=1024 * 1024)
    for number in range(1, 4):
        ledger.record_tool_call(call(number))
    offset = path.read_bytes().find(b'"c0"', offset_kib * 1024)
    assert offset >= offset_kib * 1024
    original = module._append_stamp

    def rewrite_then_stamp(home, *, include_bytes=False, before_size=0):
        if include_bytes:
            with path.open('r+b') as stream:
                stream.seek(offset)
                stream.write(b'"cX"')
        return original(home, include_bytes=include_bytes, before_size=before_size)

    monkeypatch.setattr(module, '_append_stamp', rewrite_then_stamp)
    ledger.record_tool_call(call(4))
    monkeypatch.setattr(module, '_append_stamp', original)
    with sqlite3.connect(_telemetry_shard(tmp_path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM ori_meta WHERE key LIKE 'append:%'").fetchone()[0] == 0
    for _ in range(32):
        changed = ToolTelemetryLedger(tmp_path).query_tool_calls_page(limit=1)
        if changed['coverage']['status'] == 'complete':
            break
    assert changed['coverage']['status'] == 'complete', changed['coverage']
    assert changed['view']['generation'] != first['view']['generation']
    assert changed['total_count'] == 1028 and ledger.get_tool_call('cX') is not None


# 可整读核验的前缀只接受整读见证；旧writer式抽样窗口一律撤销，不能降级回窗口外盲区。
def test_r6_window_witness_is_rejected_for_full_prefix_ledger(tmp_path):
    import sqlite3

    from agent_py_agent.agent.local_storage import owner_read_index as index_module
    from agent_py_agent.agent.observability.telemetry_ledger import _append_stamp

    ledger, path, _ = _large_telemetry_case(tmp_path, size=64 * 1024)
    before = _append_stamp(tmp_path)
    ledger.record_tool_call(call(1))
    after, raw = _append_stamp(tmp_path, include_bytes=True, before_size=before[2])
    assert isinstance(raw, bytes) and len(raw) == after[2]
    tail_start = before[2] - 8 * 1024
    mid_start = before[2] // 2
    windows = (raw[:4096], mid_start, raw[mid_start:mid_start + 4096], tail_start, raw[tail_start:])
    key = ('data', 'telemetry', 'tool_calls.jsonl')
    index_module.note_owner_append(tmp_path, key, before, after, raw_after=windows)
    with sqlite3.connect(_telemetry_shard(tmp_path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM ori_meta WHERE key LIKE 'append:%'").fetchone()[0] == 0
    assert (str(tmp_path.absolute()), key) not in index_module._PROCESS_APPENDS


# 窗口外改写只能靠真实FD元数据挡住；冻结时间的中段改写则必须靠字节窗口挡住。
def _assert_append_rejects_rewrite(tmp_path, monkeypatch, damage, *, frozen_clock=False):
    import os

    from agent_py_agent.agent.local_storage import owner_read_index as index_module
    from agent_py_agent.agent.observability import telemetry_ledger as module

    ledger, path, first = _large_telemetry_case(tmp_path, size=1024 * 1024)
    for number in range(1, 4):
        ledger.record_tool_call(call(number))
    original = module.append_text_beneath

    def corrupt(home, parts, line):
        frozen = path.stat()
        raw = path.read_bytes()
        if damage == 'replacement':
            replacement = path.with_suffix('.replacement')
            replacement.write_bytes(raw.replace(b'"c0"', b'"cX"', 1))
            replacement.replace(path)
        else:
            offset = (raw.find(b'"c0"') if damage == 'head' else
                      raw.find(b'"c0"', len(raw) // 2) if damage == 'indexed_middle' else
                      512 * 1024 + raw[:1024].find(b'"c0"') if damage == 'indexed_middle_fixed' else
                      raw.find(b'"c0"', len(raw) // 4) if damage == 'indexed_quarter' else
                      raw.rfind(b'"c0"') if damage == 'indexed_tail' else raw.rfind(b'"c3"'))
            assert offset >= 0
            with path.open('r+b') as stream:
                stream.seek(offset)
                stream.write(b'"cX"')
        if not frozen_clock:
            # 显式拉开mtime，避免依赖本机文件系统的时钟分辨率。
            os.utime(path, ns=(frozen.st_atime_ns, frozen.st_mtime_ns + 1_000_000_000))
            return original(home, parts, line)
        real_stat, real_fstat, samples = os.stat, os.fstat, []

        def freeze(info):
            if (info.st_dev, info.st_ino) != (frozen.st_dev, frozen.st_ino):
                return info
            samples.append(info.st_size)
            fields = {name: getattr(info, name) for name in dir(info) if name.startswith('st_')}
            fields.update(st_mtime_ns=frozen.st_mtime_ns, st_ctime_ns=frozen.st_ctime_ns)
            return SimpleNamespace(**fields)

        def frozen_stat(*args, **kwargs):
            return freeze(real_stat(*args, **kwargs))

        with monkeypatch.context() as clock:
            clock.setattr(os, 'stat', frozen_stat)
            clock.setattr(os, 'fstat', lambda fd: freeze(real_fstat(fd)))
            # stat替身仍支持dir_fd，不能无意把POSIX测试切到portable路径。
            clock.setattr(os, 'supports_dir_fd', {*os.supports_dir_fd, frozen_stat})
            result = original(home, parts, line)
        assert samples, '冻结时钟必须实际覆盖目标FD采样'
        return result

    monkeypatch.setattr(module, 'append_text_beneath', corrupt)
    ledger.record_tool_call(call(4))
    import sqlite3

    with sqlite3.connect(_telemetry_shard(tmp_path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM ori_meta WHERE key LIKE 'append:%'").fetchone()[0] == 0
    assert (str(tmp_path.absolute()), ('data', 'telemetry', 'tool_calls.jsonl')) not in index_module._PROCESS_APPENDS
    proofs, original_prove = [], module.OwnerReadIndex._prove_prefix

    def prove(index, *args, **kwargs):
        proofs.append(True)
        return original_prove(index, *args, **kwargs)

    monkeypatch.setattr(module.OwnerReadIndex, '_prove_prefix', prove)
    # 撤销见证后的全前缀复核允许分拍，不能把既有1500ms预算放大或绕过。
    for _ in range(32):
        changed = ToolTelemetryLedger(tmp_path).query_tool_calls_page(limit=1)
        if changed['coverage']['status'] == 'complete':
            break
    assert changed['coverage']['status'] == 'complete', changed['coverage']
    assert changed['total_count'] == 1028
    assert ledger.get_tool_call('cX') is not None
    if damage != 'replacement':
        assert proofs, '见证撤销后必须实际走预算内的完整前缀复核'
    if damage == 'pending_tail':
        # 只改未索引尾部不污染旧前缀，复核后可保留原代次与固定旧view。
        assert changed['view']['generation'] == first['view']['generation']
        old = ledger.query_tool_calls_page(view=first['view'])
        assert old['coverage']['status'] == 'complete' and old['total_count'] == 1024
        assert ledger.get_tool_call('c3') is None
    else:
        assert changed['view']['generation'] != first['view']['generation']
        assert ledger.query_tool_calls_page(view=first['view'])['coverage']['status'] == 'unavailable'


# 无效、缺失或非增长见证必须同时撤销数据库和进程内的旧加速链。
@pytest.mark.parametrize('invalid', ['none', 'no_growth', 'short_full', 'bad_three', 'bad_five'])
def test_r5_invalid_append_witness_revokes_previous(tmp_path, invalid):
    import sqlite3

    from agent_py_agent.agent.local_storage import owner_read_index as module
    from agent_py_agent.agent.observability.telemetry_ledger import _append_stamp

    ledger = ToolTelemetryLedger(tmp_path)
    ledger.record_tool_call(call(0))
    assert ledger.query_tool_calls_page()['coverage']['status'] == 'complete'
    before = _append_stamp(tmp_path)
    ledger.record_tool_call(call(1))
    after, raw = _append_stamp(tmp_path, include_bytes=True, before_size=before[2])
    key = (str(tmp_path.absolute()), ('data', 'telemetry', 'tool_calls.jsonl'))
    assert key in module._PROCESS_APPENDS
    if invalid == 'no_growth':
        before = after
    raw = {'none': None, 'no_growth': raw, 'short_full': b'',
           'bad_three': (b'', 0, b''), 'bad_five': (b'', 0, b'', 0, b'')}[invalid]
    module.note_owner_append(tmp_path, key[1], before, after, raw_after=raw)
    assert key not in module._PROCESS_APPENDS
    with sqlite3.connect(_telemetry_shard(tmp_path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM ori_meta WHERE key LIKE 'append:%'").fetchone()[0] == 0


# 两条追加路径均须在第一次write之前发表准确FD stamp，不把其它上下文的结果混进来。
@pytest.mark.parametrize('portable', [False, True])
def test_r5_append_captures_prewrite_fd_stamp(tmp_path, monkeypatch, portable):
    from contextvars import Context

    from agent_py_agent.agent.common import nofollow_fs as module

    assert callable(getattr(module, 'last_append_pre_stamp', None))
    path = tmp_path / 'append.txt'
    path.write_text('before')
    info = path.stat()
    expected = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    original, observed = module.os.write, []

    def observe(fd, payload):
        observed.append(module.last_append_pre_stamp())
        return original(fd, payload)

    if portable:
        monkeypatch.setattr(module, '_supports_dir_fd', lambda: False)
    monkeypatch.setattr(module.os, 'write', observe)
    Context().run(module.append_text_beneath, tmp_path, ('append.txt',), 'after')
    assert observed == [expected]
    assert path.read_text() == 'beforeafter'
    assert Context().run(module.last_append_pre_stamp) is None


# 连续多次写入不推进读水位，随后清空进程缓存，仍须靠持久见证只读增量。
def test_r4_chained_append_witness_survives_cold_reader(tmp_path, monkeypatch):
    import hashlib
    import json
    import sqlite3
    import subprocess
    import sys

    from agent_py_agent.agent.local_storage import owner_read_index as module

    _, path, first = _large_telemetry_case(tmp_path, size=1024 * 1024)
    code = '''import sys
from agent_py_agent.agent.observability.telemetry_ledger import ToolTelemetryLedger
ledger = ToolTelemetryLedger(sys.argv[1])
for number in range(1, 31):
    ledger.record_tool_call(dict(call_id=f'c{number}', tool_name='read'))
'''
    subprocess.run([sys.executable, '-B', '-c', code, str(tmp_path)], check=True, timeout=30)
    with sqlite3.connect(_telemetry_shard(tmp_path)) as connection:
        saved = connection.execute("SELECT value FROM ori_meta WHERE key LIKE 'append:%'").fetchone()
        assert saved is not None, '跨越8 KiB未索引尾部后，追加见证丢失'
        proof = json.loads(saved[0])
    with path.open('rb') as stream:
        stream.seek(first['view']['through'])
        delta = stream.read()
    assert len(delta) > 8192
    hasher = module._ResumableSha256.from_state(proof[4]['state'], len(delta))
    assert hasher.hexdigest() == hashlib.sha256(delta).hexdigest()
    with module._PROCESS_MEMO_LOCK:
        module._PROCESS_APPENDS.clear()
        module._PROCESS_MEMOS.clear()
    original = module._Budget

    def tight(*args, **kwargs):
        return original(max_bytes=16 * 1024)

    monkeypatch.setattr(module, '_Budget', tight)
    page = ToolTelemetryLedger(tmp_path).query_tool_calls_page(limit=30, cursor=1024)
    assert page['coverage']['status'] == 'complete', page['coverage']
    assert page['view']['generation'] == first['view']['generation']
    assert page['total_count'] == 1054
    assert [row['call_id'] for row in page['rows']] == [f'c{number}' for number in range(1, 31)]
    with sqlite3.connect(_telemetry_shard(tmp_path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM ori_meta WHERE key LIKE 'append:%'").fetchone()[0] == 0


# 追加已成功后，见证短读只能丢弃加速证明，不能把业务写入改报失败。
def test_r4_short_witness_read_preserves_successful_append(tmp_path, monkeypatch):
    import os

    ledger, path, first = _large_telemetry_case(tmp_path, size=64 * 1024)
    original, short_reads = os.pread, []
    identity = (path.stat().st_dev, path.stat().st_ino)

    def short_read(descriptor, maximum, offset):
        info = os.fstat(descriptor)
        if (info.st_dev, info.st_ino) == identity and not short_reads:
            short_reads.append(offset)
            return b''
        return original(descriptor, maximum, offset)

    monkeypatch.setattr(os, 'pread', short_read)
    assert ledger.record_tool_call(call(1)).call_id == 'c1'
    page = ToolTelemetryLedger(tmp_path).query_tool_calls_page(limit=1, cursor=64)
    assert short_reads and page['coverage']['status'] == 'complete'
    assert page['view']['generation'] == first['view']['generation']
    assert page['total_count'] == 65 and page['rows'][0]['call_id'] == 'c1'


# LLM: 真实账本与inspector共用原读索引，不直接修改索引或伪造查询结果。
# 函数用途: 验证封卷后inspector仍完整查询新活动卷。
def test_inspector_stays_complete_after_telemetry_volume_seal(tmp_path, monkeypatch):
    from agent_py_agent.agent.observability import telemetry_ledger as telemetry

    ledger = ToolTelemetryLedger(tmp_path)
    inspector = TaskCallInspector(tmp_path)
    inspector.upsert_task_call(dict(task_id='t1', owner_id='o1', status='running'))
    ledger.record_tool_call(call(1))
    before = ledger.query_tool_calls_page(limit=1)
    monkeypatch.setattr(telemetry, 'TELEMETRY_VOLUME_MAX_BYTES', 1)
    ledger.record_tool_call(call(2))
    monkeypatch.setattr(telemetry, 'TELEMETRY_VOLUME_MAX_BYTES', 4096)
    ledger.record_tool_call(call(3))

    detail = inspector.get_task_call_detail('t1', ledger)
    assert detail['tool_summary']['total_calls'] == 1
    assert [row['call_id'] for row in detail['tool_calls']] == ['c3']
    current = telemetry.require_complete(ledger.query_tool_calls_page(limit=1))
    assert current['view']['generation'] != before['view']['generation']
    assert current['total_count'] == 1


# LLM: 复用verification真实公共出口夹具，断言封卷与业务验证回执均完成。
# 函数用途: 验证运行时自动记账也触发分卷，而不只是直接调用账本。
def test_verification_runtime_seals_telemetry_and_preserves_receipt(tmp_path, monkeypatch):
    import json

    from test_verification_runtime import _agent, _call, _success

    from agent_py_agent.agent.observability import telemetry_ledger as telemetry
    from agent_py_agent.agent.verification.runtime import record_tool_verification

    agent, project, home = _agent(tmp_path)
    home.mkdir()
    monkeypatch.setattr(telemetry, 'TELEMETRY_VOLUME_MAX_BYTES', 1)
    tool_call = _call('run_command', {'command': 'pytest -q', 'working_dir': str(project)})
    result = record_tool_verification(agent, tool_call, _success(
        tool_call, '1 passed', {'process': {'status': 'exited', 'return_code': 0}}))
    assert result.ok and 'verification_evidence' in result.metadata['handler_details']
    root = home / 'data/telemetry'
    sealed = list(root.glob('tool_calls.*.jsonl'))
    assert len(sealed) == 1
    assert json.loads(sealed[0].read_text())['call_id'] == 'call-1'
    assert (root / 'tool_calls.jsonl').is_file()


def _real_home(path):
    from dataclasses import replace

    from agent_py_agent.agent.user_space.home_layout import home_paths

    return replace(home_paths(path), owner_home_dir=path, owner_id='one')
