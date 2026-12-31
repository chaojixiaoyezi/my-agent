"""S3 执行指纹抽取：真实形状的 shell 命令（heredoc、cd&&bash、环境前缀、管道、绝对/相对路径、脚本删除、凭据 heredoc）。"""
from __future__ import annotations

import json

from agent_py_agent.agent.assets.usage_fingerprints import (
    body_sha256,
    classify_shell_call,
    command_mix_bucket,
    normalize_template_text,
)
from agent_py_agent.agent.assets.usage_store import file_hasher


def _one(command, **options):
    records = classify_shell_call(command, cwd="/ws", workspace_root="/ws", **options)
    return records[0], records


def test_heredoc_with_quotes_hashes_normalized_body_and_never_returns_it():
    body = "import json\nprint(json.dumps({'k': \"v\"}))   \n"
    first, _ = _one(f"python3 - <<'EOF'\n{body}EOF")
    crlf, _ = _one("python3 - <<'EOF'\r\nimport json\r\nprint(json.dumps({'k': \"v\"}))\r\nEOF")
    assert first["kind"] == crlf["kind"] == "heredoc"
    assert first["content_sha256"] == crlf["content_sha256"] == body_sha256(body)
    assert first["fingerprint"] == crlf["fingerprint"]
    assert "json.dumps" not in json.dumps(first) and first["label"] == "python3 inline"
    other, _ = _one("python3 - <<\"EOF\"\nprint(2)\nEOF")
    assert other["fingerprint"] != first["fingerprint"]
    assert command_mix_bucket(first["kind"]) == "adhoc_inline"


def test_cd_then_bash_resolves_workspace_relative_path_and_normalizes_args():
    record, records = _one("cd /ws/monitor && bash run_round.sh --round 12 2>&1 | tail -n 50")
    assert len(records) == 1
    assert (record["kind"], record["path"], record["args"]) == ("script", "monitor/run_round.sh", "--round <n>")
    again, _ = _one("cd monitor && bash run_round.sh --round 13 2>&1 | tail -n 50")
    assert again["fingerprint"] == record["fingerprint"] and again["path"] == "monitor/run_round.sh"
    assert command_mix_bucket(record["kind"]) == "fixed_script"


def test_env_prefix_timeout_and_secret_flags_are_stripped_or_masked():
    record, _ = _one("FOO=1 API_TOKEN=abc timeout 30 python3 -u tools/rz_search.py --ip 10.1.2.3 "
                     "--token sk-abcdefghijklmnopqrstuvwxyz0123456789")
    assert (record["kind"], record["path"]) == ("script", "tools/rz_search.py")
    assert "sk-abcdef" not in record["args"] and "--token <redacted>" in record["args"]


def test_pipeline_absolute_relative_and_direct_paths():
    absolute, _ = _one("/ws/tmp/pcap_flags.py 2026-12-08T10:00:00 | grep -c flag")
    direct, _ = _one("./scripts/collect.sh a b")
    outside, _ = _one("bash /opt/tools/x.sh")
    assert (absolute["path"], absolute["args"]) == ("tmp/pcap_flags.py", "<ts>")
    assert direct["path"] == "scripts/collect.sh"
    assert outside["path"] == "/opt/tools/x.sh"
    module, _ = _one("python3 -m json.tool data.json")
    assert module["kind"] == "template"


def test_two_scripts_in_one_call_keep_primary_first_and_record_secondary():
    _, records = _one("bash monitor/judge.sh && python3 monitor/append_round_log.py --ok")
    assert [record["path"] for record in records] == ["monitor/judge.sh", "monitor/append_round_log.py"]


def test_doc_read_and_template_normalization():
    doc, _ = _one("cat monitor/ROUND_PROCEDURE.md")
    assert (doc["kind"], doc["path"], doc["label"]) == ("doc_read", "monitor/ROUND_PROCEDURE.md", "ROUND_PROCEDURE.md")
    first, _ = _one("ls -la /private/tmp/run.ab12cd/pending/2026-12-08 | wc -l")
    second, _ = _one("ls -la /private/tmp/run.ff99ee/pending/2026-12-09 | wc -l")
    assert first["kind"] == "template" and first["fingerprint"] == second["fingerprint"] and first["label"] == "ls"
    assert normalize_template_text("job 1234 at 2026-12-08T10:00:00+08:00 id deadbeef12") == "job <n> at <ts> id <id>"
    unbalanced, _ = _one("echo 'unbalanced")
    assert unbalanced["kind"] == "template"


def test_script_deleted_after_run_keeps_path_with_empty_sha(tmp_path):
    script = tmp_path / "monitor" / "judge.py"
    script.parent.mkdir()
    script.write_text("print('judge')\n", encoding="utf-8")
    hasher = file_hasher(tmp_path)
    present = classify_shell_call("python3 monitor/judge.py", cwd=str(tmp_path), workspace_root=str(tmp_path),
                                  hash_file=hasher)[0]
    script.unlink()
    missing = classify_shell_call("python3 monitor/judge.py", cwd=str(tmp_path), workspace_root=str(tmp_path),
                                  hash_file=file_hasher(tmp_path))[0]
    assert len(present["content_sha256"]) == 64
    assert missing["content_sha256"] == "" and missing["path"] == present["path"] == "monitor/judge.py"
    assert missing["fingerprint"] != present["fingerprint"]


def test_secrets_like_heredoc_keeps_only_hashes(tmp_path):
    secret_file = tmp_path / "secrets" / "tss.json"
    secret_file.parent.mkdir()
    secret_file.write_text('{"password": "Pa55-word-Real"}', encoding="utf-8")
    command = ("python3 - <<'EOF'\nimport json\nc = json.load(open('secrets/tss.json'))\n"
               "print('export TSS_PASSWORD=' + c['password'])\nEOF")
    records = classify_shell_call(command, cwd=str(tmp_path), workspace_root=str(tmp_path), hash_file=file_hasher(tmp_path))
    text = json.dumps(records)
    assert records[0]["kind"] == "heredoc"
    assert "Pa55" not in text and "password" not in text and "TSS_PASSWORD" not in text
    doc = classify_shell_call("cat secrets/tss.json", cwd=str(tmp_path), workspace_root=str(tmp_path),
                              hash_file=file_hasher(tmp_path))[0]
    # 凭据样路径不读取不哈希，只留路径。
    assert doc["kind"] == "doc_read" and doc["content_sha256"] == ""
