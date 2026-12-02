# LLM: 用真实遥测账本格式与 OwnerReadIndex 验证大批投影按行边界分轮提交；只在发布入口注入 SQLite 进度中断模拟预算耗尽。
# 模块用途: 覆盖 A06：单次推进被预算中断时已提交前缀不回滚，through 落在原行结束位置，重复推进完整覆盖。
import json
import sqlite3

from agent_py_agent.agent.local_storage import owner_read_index as ori
from agent_py_agent.agent.local_storage.owner_read_index import OwnerReadIndex
from agent_py_agent.agent.observability import telemetry_ledger as tl

_ROWS = 3500


# 函数用途: 写一个按账本原格式编码的旧遥测卷，返回每行结束偏移。
def _source(owner):
    directory = owner.joinpath(*tl.PARTS)
    directory.mkdir(parents=True, exist_ok=True)
    ends, size = set(), 0
    with open(directory / 'tool_calls.jsonl', 'wb') as handle:
        for number in range(_ROWS):
            item = tl.ToolCallRecord(call_id=f'call-{number:06d}', tool_name=f'tool_{number % 7}',
                                     started_at=1_700_000_000.0 + number, ended_at=1_700_000_000.5 + number,
                                     duration_ms=float(number % 97), args_summary={'q': 'x' * 64})
            line = json.dumps(item.to_dict(), ensure_ascii=False, sort_keys=True).encode() + b'\n'
            handle.write(line)
            size += len(line)
            ends.add(size)
    return ends, size


def test_budget_interrupt_keeps_committed_line_prefix(tmp_path, monkeypatch):
    owner = tmp_path / 'owner'
    ends, size = _source(owner)
    real, calls = ori.OwnerReadIndex._publish, {'count': 0}

    # LLM: 每次推进的第三次及以后的发布、或任何超过两页的大批发布，都像真实进度处理器那样抛 SQLITE_INTERRUPT。
    # 函数用途: 模拟一次推进内 SQLite 工作量预算耗尽。
    def interrupted(self, connection, old, checkpoint, parsed, observed, validation):
        calls['count'] += 1
        if calls['count'] > 2 or len(parsed['records']) > 2 * ori._OWNER_INDEX_MAX_PAGE_ROWS:
            error = sqlite3.OperationalError('interrupted')
            error.sqlite_errorcode = sqlite3.SQLITE_INTERRUPT
            raise error
        return real(self, connection, old, checkpoint, parsed, observed, validation)

    monkeypatch.setattr(ori.OwnerReadIndex, '_publish', interrupted)
    index = OwnerReadIndex(owner)
    view = index.advance('telemetry', (*tl.PARTS, 'tool_calls.jsonl'))
    first = index._last_advance_checkpoint
    assert view['status'] == 'partial'
    assert first is not None and 0 < first['through'] < size and first['through'] in ends
    progress = [first['through']]
    for _ in range(10):
        calls['count'] = 0
        view = index.advance('telemetry', (*tl.PARTS, 'tool_calls.jsonl'))
        progress.append(index._last_advance_checkpoint['through'])
        if view['status'] == 'complete':
            break
    assert view['status'] == 'complete' and progress[-1] == size
    assert progress == sorted(progress) and all(item in ends for item in progress)
    result = index.query(view, limit=1000)
    assert result['coverage']['status'] == 'complete'
