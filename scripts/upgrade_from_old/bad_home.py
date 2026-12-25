"""从完整放大盘取三种破损和无读权限副本，逐户逐类接管再重开，独立验证业务请求。"""

import json
import shutil
import sys
from collections import Counter
from hashlib import sha256
from pathlib import Path

from damage import CASES, key_for
from inventory import ask_all, journal, scheduler
from lab import PEOPLE, Lab, owner, save
from record import due_round
from upgrade import install, readback

from agent_py_agent.agent.user_space import kept_files


def digest(body):
    return sha256(body).hexdigest()


def buckets(home):
    for who in PEOPLE:
        root = owner(home, who).home_dir
        for family in kept_files.FAMILIES.values():
            if family.scope == "gateway":
                if who == "main":
                    yield "gateway", root / "workspace/runtime/services/gateway", family
            else:
                yield who, root, family


def inject(base, family, files, case, *, neighboring):
    key = key_for(family, "broken-" + family.name)
    parts = list(family.materialize_relative_path(key))
    # 单例绑定损坏会影响本工作区的路由，另在同一户的相邻工作区放坏件作对照。
    if parts[:3] == ["workspace", "runtime", "workspaces"]:
        if neighboring:
            parts[3] = "neighbor"
        else:
            (workspace,) = (base.joinpath(*parts[:3])).iterdir()
            parts[3] = workspace.name
    path = base.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    assert not path.is_symlink()
    original = path.read_bytes() if path.exists() else None
    if original is None and files:
        original = files[0][1].read_bytes()
    if case == "unreadable" and original is not None:
        body = original
    elif case == "half" and original:
        body = original[:len(original) // 2]
    else:
        body = CASES[case]
    path.write_bytes(body)
    if case == "unreadable":
        path.chmod(0)
    ref = kept_files.resolve_kept_path(path)
    assert ref.family == family
    return ref.key, path, body


def adopt(root, label):
    case = label.removeprefix("neighbor-")
    assert case in {"broken", "empty", "half", "unreadable", "intact"}
    home = root / "data"
    shutil.copytree(root / "enlarged", home, symlinks=True)
    manifest = json.loads((root / "enlarged.json").read_bytes())
    compare = {}
    count = Counter()
    with kept_files.writable_process_scope(True):
        for who, base, family in buckets(home):
            files = kept_files._scan_family_legacy_files(base, family)
            expected = {key: digest(path.read_bytes()) for key, path in files}
            if family.name in ("gateway_response", "user_ws_guidance_input_index") and who in ("gateway", "ou_red"):
                hashes = manifest[family.relative_dir[-1]]
                by_leaf = {Path(key).name: value for key, value in expected.items()}
                assert all(by_leaf[key] == value for key, value in hashes.items())
                count["enlarged"] += len(hashes)
            damaged = None
            bad_digest = None
            if case != "intact" and who in ("gateway", "main", "ou_red"):
                damaged, path, body = inject(base, family, files, case, neighboring=case != label)
                bad_digest = digest(body)
                expected.pop(damaged, None)
                count["damage"] += 1
            result = kept_files.switch_family(base, family)
            compare[who, family.name] = (expected, damaged, result, bad_digest)
        kept_files.close_connections()
        with (root / (label + "-check.jsonl")).open("x") as stream:
            for who, base, family in buckets(home):
                expected, damaged, change, bad_digest = compare[who, family.name]
                with kept_files.read_connection(base, scope=family.scope) as db:
                    rows = db.execute("SELECT key,body FROM kept_files WHERE family=?", (family.name,))
                    actual = Counter((key, digest(family.plain(value))) for key, value in rows)
                if damaged:
                    if actual.pop((damaged, bad_digest), 0):
                        count["opaque"] += 1
                    else:
                        path = base.joinpath(*family.materialize_relative_path(damaged))
                        if case == "unreadable":
                            assert path.stat().st_mode & 0o777 == 0
                        else:
                            assert digest(path.read_bytes()) == bad_digest
                        count["held"] += 1
                expected_rows = Counter(expected.items())
                row = {"owner": who, "family": family.name, "damaged": damaged, "change": change,
                       "good": len(expected), "lost": list(expected_rows - actual), "extra": list(actual - expected_rows)}
                stream.write(json.dumps(row) + "\n")
                count["good"] += len(expected)
                count["lost"] += len(row["lost"])
                count["extra"] += len(row["extra"])
                count["buckets"] += 1
        kept_files.close_connections()
    save(root / (label + "-counts.json"), count)
    print(label, dict(count), flush=True)
    assert not count["lost"] and not count["extra"]


def probe(root, case, port):
    lab = Lab(root, port, python=install(root))
    old = json.loads((root / "normal-old.json").read_bytes())
    with lab.peers():
        try:
            lab.start()
            ask_all(lab, case)
            questions = json.loads((root / (case + "-next.json")).read_bytes())
            save(root / (case + "-http.json"), readback(lab, questions))
            save(root / (case + "-status.json"), {who: lab.control(who, "/status") for who in PEOPLE})
            try:
                due_round(lab, old)
            except AssertionError as exc:
                print("到期未全结算", str(exc), flush=True)
        finally:
            if lab.proc is not None:
                print("退出", lab.stop())
            save(root / (case + "-calls.json"), lab.calls)
    runs = {who: journal(scheduler(owner(lab.home, who))) for who in PEOPLE}
    save(root / (case + "-history.json"), runs)
    print(case, {who: len(rows) for who, rows in runs.items()})


if __name__ == "__main__":
    _, base, action, case, port = sys.argv
    parent = Path(base)
    if action == "adopt":
        adopt(parent, case)
    elif action == "probe":
        probe(parent, case, int(port))
    else:
        raise ValueError(action)
