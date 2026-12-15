"""只读统计 264 的封存合成清单，或本进程刚创建的两个测试 owner。

命令行只接受指定 synthetic1002 目录，不遍历其 fixture，也不打开正文。
--owner 按种类筛选；--json 接收文件名，在独立的试验输出目录排他创建。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

if __package__:
    from .storage_file_classes import KINDS, classify
else:
    from storage_file_classes import KINDS, classify

LAB = Path("/private/tmp/xh")
SEALED = LAB / "next-m1-many-owner-fixture" / "synthetic1002"
RESULTS = LAB / "next-m1-storage-file-count-gate"
DIGEST = "eee7307964263d7169b030f25db74662b9e2780d75fdaa173a47d51d0fe412c1"
SIZE = 49_430_376
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def aggregate(rows, owner=None):
    """rows 是 (Home 相对名、字节数)；OUT 单列、仍纳入实物总计。"""
    counts = {}
    files = size = out = 0
    for relative, length in rows:
        kind, label = classify(relative)
        if owner is not None and kind != owner:
            continue
        files += 1
        size += length
        out += label.startswith("OUT.")
        entry = counts.setdefault(kind, {}).setdefault(label, {"files": 0, "bytes": 0})
        entry["files"] += 1
        entry["bytes"] += length
    return {"files": files, "bytes": size, "platform": files - out, "out": out, "classes": counts}


def _private(fd):
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("需要当前用户的专用目录（0700）")


@contextmanager
def _lab_fd(*, output=False):
    # 不接收用户提供的目录。每级用相对描述符打开，根到叶均不跟随链接。
    fd = os.open("/", _DIR)
    try:
        target = RESULTS if output else SEALED
        for part in target.parts[1:]:
            child = os.open(part, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
            if part == "xh":
                info = os.fstat(fd)
                if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                    raise ValueError("试验根目录归属或权限不符")
            elif part not in {"private", "tmp"}:
                _private(fd)
        yield fd
    finally:
        os.close(fd)


def _file(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1):
        raise ValueError("只接受当前用户的单链接普通文件")


def census(home: str, owner=None):
    if home != str(SEALED) or (owner is not None and owner not in KINDS):
        raise ValueError("仅允许 264 封存的合成样本与固定 owner 类型")
    with _lab_fd() as fd:
        before = os.stat("manifest.json", dir_fd=fd, follow_symlinks=False)
        _file(before)
        if before.st_size != SIZE:
            raise ValueError("合成清单尺寸不符")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open("manifest.json", flags, dir_fd=fd), "rb") as stream:
            current = os.fstat(stream.fileno())
            _file(current)
            if not os.path.samestat(before, current):
                raise ValueError("清单已被替换")
            raw = stream.read(SIZE + 1)
    if hashlib.sha256(raw).hexdigest() != DIGEST:
        raise ValueError("清单摘要不符")
    doc = json.loads(raw)
    if (doc["schema"] != "synthetic-owner-idle.v1" or doc["owners_added"] != 1000
            or len(doc["entries"]) != 236_499):
        raise ValueError("合成清单格式不符")
    rows = ((name, meta["size"]) for name, meta in doc["entries"].items() if not meta.get("dir"))
    result = aggregate(rows)
    if (result["files"], result["bytes"]) != (doc["files"], doc["bytes"]):
        raise ValueError("清单对账不一致")
    if owner is None:
        return result
    subset = result["classes"].get(owner, {})
    files = sum(v["files"] for v in subset.values())
    out = sum(v["files"] for k, v in subset.items() if k.startswith("OUT."))
    return {"files": files, "bytes": sum(v["bytes"] for v in subset.values()),
            "platform": files - out, "out": out, "classes": {owner: subset}}


@contextmanager
def fresh_sample():
    """仅提供新建测试目录的计数闭包，不向调用者暴露任意目录扫描接口。"""
    with tempfile.TemporaryDirectory(prefix="storage-count-") as temp:
        root = Path(temp).resolve(strict=True)
        data = root / "data"
        data.mkdir(mode=0o700)
        fd = os.open(data, _DIR)
        try:
            _private(fd)
            identity = os.fstat(fd)

            def snapshot():
                remaining = 10_000
                if not os.path.samestat(identity, data.lstat()):
                    raise ValueError("合成目录已被替换")

                def entries(directory, prefix, depth):
                    nonlocal remaining
                    if depth > 40:
                        raise ValueError("测试目录过深")
                    with os.scandir(directory) as items:
                        for item in items:
                            remaining -= 1
                            if remaining < 0:
                                raise ValueError("超过双户样本上限")
                            info = item.stat(follow_symlinks=False)
                            if info.st_dev != identity.st_dev or info.st_uid != identity.st_uid:
                                raise ValueError("合成目录跨设备或属主")
                            key = prefix + item.name
                            if stat.S_ISDIR(info.st_mode):
                                child = os.open(item.name, _DIR, dir_fd=directory)
                                try:
                                    if not os.path.samestat(info, os.fstat(child)):
                                        raise ValueError("测试目录已变更")
                                    yield from entries(child, key + "/", depth + 1)
                                finally:
                                    os.close(child)
                            else:
                                _file(info)
                                yield key, info.st_size

                return aggregate(entries(fd, "", 0))

            yield data, snapshot
        finally:
            os.close(fd)


def write_result(name, payload):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}\.json", name):
        raise ValueError("只接受独立输出目录中的新 JSON 文件名")
    with _lab_fd(output=True) as fd:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(name, flags, 0o600, dir_fd=fd), "w") as stream:
            print(payload, file=stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("home")
    parser.add_argument("--owner", choices=KINDS)
    parser.add_argument("--json", metavar="NAME.json")
    args = parser.parse_args()
    try:
        result = census(args.home, args.owner)
        payload = json.dumps(result, sort_keys=True)
        if args.json:
            write_result(args.json, payload)
        print("owner kind | files | bytes | largest class", file=sys.stderr)
        for kind, counts in result["classes"].items():
            files = sum(v["files"] for v in counts.values())
            size = sum(v["bytes"] for v in counts.values())
            top = max(counts, key=lambda k: counts[k]["files"], default="-")
            print(kind, files, size, top, sep=" | ", file=sys.stderr)
        print(payload)
    except (ValueError, OSError) as exc:
        parser.error(str(exc) if isinstance(exc, ValueError)
                     else "请检查专用目录、合成清单及输出文件是否已存在")


if __name__ == "__main__":
    policy = "/usr/sbin/taskpolicy"
    if sys.platform == "darwin" and os.path.isfile(policy) and not os.getenv("CENSUS_THROTTLED"):
        os.environ["CENSUS_THROTTLED"] = "1"
        os.execv(policy, [policy, "-d", "throttle", sys.executable, *sys.orig_argv[1:]])
    main()
