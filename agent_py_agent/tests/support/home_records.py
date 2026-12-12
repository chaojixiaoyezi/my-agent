"""身份与索引测试共用的历史记录夹具。"""
from agent_py_agent.agent.common.json_io import append_private_jsonl_records


def seed_provider_identity(home, record):
    payload = record.to_dict(home.root)
    path = home.provider_identity_dir / f"{payload['provider']}.jsonl"
    append_private_jsonl_records(path, [payload], sort_keys=True)
    return path


def index_rows(path, **scope):
    from agent_py_agent.agent.user_space.home_indexes import (
        _latest_unique_refs,
        key_fields_for_index_file,
    )

    rows = _latest_unique_refs(path, key_fields=key_fields_for_index_file(path), limit=0)
    # 空 owner_id 表示全局索引，只有显式范围才参与筛选。
    filters = {key: str(value) for key, value in scope.items() if value}
    return [row for row in rows if all(str(row.get(key) or "") == value for key, value in filters.items())]
