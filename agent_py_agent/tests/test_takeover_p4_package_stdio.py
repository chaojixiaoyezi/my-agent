"""Phase 4.5 标准流回归，覆盖真实 CLI 与派发进程管道。"""

import errno
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.cli import bootstrap


def _cli(tmp_path):
    root = Path(__file__).resolve().parents[2]
    config = tmp_path / "minimal.yaml"
    config.write_text("gateway_port: 46103\n", encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if key in {"PATH", "SYSTEMROOT", "LANG"}}
    env.update(HOME=str(tmp_path), MY_AGENT_HOME=str(tmp_path / "agent-home"),
               XDG_CACHE_HOME=str(tmp_path / "cache"), PYTHONPATH=str(root))
    python = [sys.executable, "-B", "-u"]
    if hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled():
        python.extend(["-X", "gil=0"])
    return [*python, "-m", "agent_py_agent", "--config", str(config), "--version"], env


def test_module_cli_with_real_os_pipes(tmp_path):
    cmd, env = _cli(tmp_path)
    result = subprocess.run(cmd, cwd=tmp_path, env=env, input=b"", capture_output=True, timeout=120)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert b"my-agent" in result.stdout
    assert b"stdio reconfigure failed" not in result.stderr


def test_dispatch_capture_pipe_has_clean_eof(tmp_path):
    cmd, env = _cli(tmp_path)
    log = tmp_path / "dispatch.log"
    env.update(MY_AGENT_BOUNDED_STDIO_PATH=str(log), MY_AGENT_BOUNDED_STDIO_MAX_BYTES="16384")
    with log.open("wb") as output:
        result = subprocess.run(cmd, cwd=tmp_path, env=env, input=b"", stdout=output,
                                stderr=output, timeout=120)
    content = log.read_text(encoding="utf-8")
    receipt = json.loads(log.with_suffix(".capture.json").read_bytes())
    assert result.returncode == 0, content
    assert receipt["eof"] is True and not receipt.get("error_types"), receipt
    assert "my-agent" in content
    assert "stdio reconfigure failed" not in content
    assert "Illegal seek" not in content


@pytest.mark.parametrize("err, use_pipe", [(errno.ESPIPE, False), (errno.EIO, True)])
def test_unrelated_stream_failures_keep_diagnostic(tmp_path, monkeypatch, capsys, err, use_pipe):
    def fail(**_kwargs):
        raise OSError(err, os.strerror(err))

    if use_pipe:
        reader, writer = os.pipe()
        os.close(reader)
        source = os.fdopen(writer, "wb")
    else:
        source = (tmp_path / "ordinary.log").open("wb")
    with source:
        fake = SimpleNamespace(reconfigure=fail, fileno=source.fileno)
        monkeypatch.setattr(sys, "__stderr__", sys.stderr)
        bootstrap._reconfigure_stdio_stream("stdout", fake)
    report = capsys.readouterr().err
    assert "stdio reconfigure failed stream=stdout error_code=OSError" in report
    assert os.strerror(err) in report
