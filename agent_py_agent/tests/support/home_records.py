"""历史身份记录夹具，供读取和投影测试使用。"""
from agent_py_agent.agent.common.json_io import append_private_jsonl_records


def seed_provider_identity(home, record):
    payload = record.to_dict(home.root)
    path = home.provider_identity_dir / f"{payload['provider']}.jsonl"
    append_private_jsonl_records(path, [payload], sort_keys=True)
    return path
