"""在首次内核变更前记录原代资源，供宿主异常退出后继续收尾。"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
from pathlib import Path

from ..common.json_io import locked_json_path, write_private_json_file_atomic_unlocked
from ..common.nofollow_fs import ensure_private_dir, read_bytes_beneath, unlink_file_beneath
from ..common.process_identity import kernel_terminated, process_birth

NETNS_CLEANUP_SCHEMA = "netns_cleanup_intent.v1"


def intent_path(lease_dir: Path, slot_key: str) -> Path:
    # 常规子网槽复用同一路径和锁。显式拓扑保留原名称校验，再用定长键隔离文件名。
    slot = slot_key if slot_key.isascii() and slot_key.isdecimal() else hashlib.sha256(slot_key.encode()).hexdigest()
    return lease_dir / "cleanup" / f"{slot}.json"


def has_netns_cleanup_intent(lease_dir: Path, slot_key: str) -> bool:
    try:
        intent_path(lease_dir, slot_key).lstat()
    except FileNotFoundError:
        return False
    return True


def intent_lock(path: Path, *, blocking: bool = True):
    # 将常驻互斥侧车留在扫描目录之外，恢复只遍历仍有原代义务的记录。
    lock_dir = path.parent.parent / "cleanup-locks"
    ensure_private_dir(lock_dir, canonical_root=path.parent.parent)
    return locked_json_path(lock_dir / path.name, blocking=blocking)


def native_namespace_id(path: Path) -> list[int]:
    info = path.stat()
    return [info.st_dev, info.st_ino]


def network_domain() -> list:
    return [Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            native_namespace_id(Path("/proc/self/ns/pid")), native_namespace_id(Path("/proc/self/ns/net")),
            native_namespace_id(Path("/proc/self/ns/mnt"))]


def named_namespace_id(name: str) -> list[int] | None:
    path = Path("/run/netns") / name
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("network namespace handle is not a regular mount")
    return [info.st_dev, info.st_ino]


def new_intent(*, slot_key: str, slot_index: int, reservation_id: str, topology: dict, plan: dict) -> dict:
    pid = os.getpid()
    birth = process_birth(pid)
    if type(birth) is not int or birth <= 0:
        raise ValueError("network namespace producer identity unavailable")
    return {"schema": NETNS_CLEANUP_SCHEMA, "producer_pid": pid, "producer_birth": birth,
            "domain": network_domain(), "generation": secrets.token_hex(16),
            "slot_key": slot_key, "slot_index": slot_index, "reservation_id": reservation_id,
            "topology": topology, "plan": plan, "namespace_id": None,
            "provisioned": False, "audit_finalized": False}


def _well_formed_domain(domain: object) -> bool:
    return (type(domain) is list and len(domain) == 4 and type(domain[0]) is str and bool(domain[0])
            and all(type(item) is list and len(item) == 2 and all(type(value) is int for value in item)
                    for item in domain[1:]))


def _current_domain() -> list | None:
    try:
        domain = network_domain()
    except OSError:
        return None
    return domain if _well_formed_domain(domain) else None


def boot_changed(record: dict) -> bool:
    # 进程和内核对象都不跨启动存活。任一侧启动标识缺失、为空或不可读都按未知处理，不视为重启。
    recorded, current = record.get("domain"), _current_domain()
    return _well_formed_domain(recorded) and current is not None and recorded[0] != current[0]


def producer_has_exited(record: dict) -> bool:
    recorded, current = record.get("domain"), _current_domain()
    if not _well_formed_domain(recorded) or current is None:
        return False
    if recorded[0] != current[0]:
        return True
    if recorded != current:
        return False
    pid, birth = record["producer_pid"], record["producer_birth"]
    if type(pid) is not int or pid <= 0 or type(birth) is not int or birth <= 0:
        return False
    observed = process_birth(pid)
    return (observed is not None and observed != birth) or kernel_terminated(pid)


def read_intent(path: Path) -> dict:
    data = read_bytes_beneath(path.parent.parent, (path.parent.name, path.name), max_bytes=32768,
                             require_dir_fd=True)
    if data is None:
        raise FileNotFoundError(path)
    raw = json.loads(data)
    if (not isinstance(raw, dict) or raw.get("schema") != NETNS_CLEANUP_SCHEMA
            or not isinstance(raw.get("slot_key"), str)
            or path != intent_path(path.parent.parent, raw["slot_key"])):
        raise ValueError("invalid network namespace cleanup intent")
    for key in ("generation", "reservation_id"):
        token = raw[key]
        if not isinstance(token, str) or len(token) != 32 or any(char not in "0123456789abcdef" for char in token):
            raise ValueError("invalid network namespace cleanup generation")
    return raw


def write_intent(path: Path, record: dict) -> None:
    write_private_json_file_atomic_unlocked(path, record)


def publish_audit_cut(path: Path, record: dict) -> None:
    updated = {**record, "audit_finalized": True}
    write_intent(path, updated)
    record.update(updated)


def remove_intent(path: Path) -> None:
    try:
        unlink_file_beneath(path.parent.parent, (path.parent.name, path.name))
    except FileNotFoundError:
        pass


def peer_mac(generation: str, *, namespace: bool) -> str:
    suffix = hashlib.sha256(generation.encode()).digest()[:5]
    return (b"\x06" if namespace else b"\x02").hex() + ":" + suffix.hex(":")


def tag_nftables_table(policy: str, generation: str) -> str:
    start, tail = policy.split("\n", 1)
    declaration = start.removesuffix("{").strip()
    # nft JSON 不公开 table comment。独立命名计数器仅充当内核原代身份，不接入任何规则。
    return f"create {declaration}\n{start}\n    counter myagent_{generation} {{ }}\n{tail}"
