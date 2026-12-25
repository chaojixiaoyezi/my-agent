"""每个登记目录、每种异常独立切换，核对原件、同目录对照、日志和实际接收内容。"""

import json
import logging
import os
import signal
import sqlite3
import sys
from collections import Counter
from io import StringIO
from pathlib import Path

from agent_py_agent.agent.user_space import kept_files as kept

CASES = {
    "broken": b"\xff\xfe\x81\n",
    "half": b'{"id":"old","value":',
    "empty": b"",
    "unreadable": b'{"id":"private"}\n',
    "wrong": b'{"id":"old","owner_id":"providers/feishu/users/ou_blue","user_id":"ou_blue"}\n',
    "symlink": b'{"id":"link"}\n',
    "hardlink": b'{"id":"two"}\n',
    "control": b'{"id":"normal"}\n',
}


def key_for(f, prefix):
    suffix = f.filename_suffix
    name = prefix + suffix if suffix.startswith(".") else suffix
    return "/".join([prefix] * f.wildcard_count + [name])


def write_bad(path, case, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    other = path.with_name("." + path.name + ".other")
    if case == "hardlink":
        other.write_bytes(body)
        os.link(other, path)
    elif case == "symlink":
        other.write_bytes(body)
        path.symlink_to(other)
    else:
        path.write_bytes(body)
    if case == "unreadable":
        path.chmod(0)


def check_one(home, f, case, body):
    base = home / "owners/providers/feishu/users/ou_red"
    if f.scope == "gateway":
        base = home / "owners/local/main/workspace/runtime/services/gateway"
    key = key_for(f, "old")
    path = base.joinpath(*f.materialize_relative_path(key))
    write_bad(path, case, body)
    paired = key_for(f, "paired")
    if paired != key:
        write_bad(base.joinpath(*f.materialize_relative_path(paired)), "control", CASES["control"])
    messages = StringIO()
    logger = logging.getLogger()
    handler = logging.StreamHandler(messages)
    logger.addHandler(handler)
    result = {"family": f.name, "case": case}
    try:
        result["change"] = kept.switch_family(base, f)
        with kept.read_connection(base, scope=f.scope) as db:
            rows = {k: f.plain(b) for k, b in db.execute("SELECT key,body FROM kept_files WHERE family=?", (f.name,))}
            result["took"] = rows.get(key) == body
            if paired != key:
                result["neighbor"] = rows.get(paired) == CASES["control"]
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        result["failure"] = repr(exc)
    finally:
        logger.removeHandler(handler)
    result["retained"] = os.path.lexists(path)
    result["message"] = messages.getvalue()
    result["logged"] = path.name in result["message"]
    if case == "unreadable" and result["retained"]:
        path.chmod(0o600)
    return result


if __name__ == "__main__":
    signal.alarm(420)
    parent = Path(sys.argv[1])
    parent.mkdir()
    kept.declare_writable_process()
    with (parent / "out.jsonl").open("x") as out:
        for case, body in CASES.items():
            totals = Counter()
            for family in kept.FAMILIES.values():
                result = check_one(parent / case, family, case, body)
                out.write(json.dumps(result, ensure_ascii=False) + "\n")
                totals.update(k for k in ("took", "logged", "retained", "failure", "neighbor") if result.get(k))
            kept.close_connections()
            print(case, len(kept.FAMILIES), totals, flush=True)
