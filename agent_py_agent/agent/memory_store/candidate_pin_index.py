"""Per-projection proof of the position/identity sub-index of a sealed candidate ledger.

Only authenticated branch identities, row references and pin contributions are
retained. Never keep an editable candidate or an earlier ledger's raw bytes.
"""
from __future__ import annotations

import hashlib
import json
import marshal
import zlib
from collections import Counter
from copy import copy
from dataclasses import dataclass, field
from itertools import chain


# 只展开本进程刚从已验 JSON 生成的叶组。按原树路由查询，不另存全量键值表。
def _unpack(branch):
    return marshal.loads(zlib.decompress(branch), allow_code=False) if isinstance(branch, bytes) else branch


def _changed_tree(read, directory, reference, previous, prefix, removed, added):
    """Compare at the same trie route. Only reopen changed branches, including splits."""
    if reference is None and previous is None:
        return None
    children, entries = {}, {}
    prior, old, leaves = _unpack(previous) if previous else (None, {}, {})
    if reference is not None:
        if type(reference) is not dict or set(reference) != {"ref", "maximum"}:
            raise ValueError("invalid candidate root")
        seal = reference["ref"]
        if (type(seal) is not dict or type(seal.get("byte_length")) is not int
                or type(seal.get("sha256")) is not str or type(seal.get("ref")) is not str):
            raise ValueError("invalid candidate root seal")
        if seal == prior:
            return previous
        raw = yield from read(directory, seal, ".json")
        node = json.loads(raw)
        if (type(node) is not dict or set(node) not in ({"entries"}, {"children"})
                or type(next(iter(node.values()))) is not dict):
            raise ValueError("invalid candidate index")
        if "entries" in node:
            if len(node["entries"]) > 8:
                raise ValueError("candidate leaf exceeds fanout")
            for key, value in node["entries"].items():
                if key.startswith(("pos/", "row/")):
                    if not hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest().startswith(prefix):
                        raise ValueError("candidate index route mismatch")
                    entries[key] = value
        else:
            children = node["children"]
            if (len(prefix) >= 64 or len(children) > 16
                    or any(len(key) != 1 or key not in "0123456789abcdef" for key in children)):
                raise ValueError("invalid candidate branch")
    if removed is None:
        added[0] += len(entries)
    else:
        removed.update(leaves)
        added.update(entries)
    branches = {}
    for digit in old.keys() | children.keys():
        branch = yield from _changed_tree(read, directory, children.get(digit), old.get(digit),
                                          prefix + digit, removed, added)
        if branch is not None:
            branches[digit] = branch
    if reference is None:
        return None
    branch = reference["ref"], branches, entries
    # 只合并直接挂叶的分支，单次解包最多 16 × 8 项，分裂和合并仍按原封印求差。
    if branches and all(isinstance(child, tuple) and not child[1] for child in branches.values()):
        return zlib.compress(marshal.dumps(branch, 2), 1)
    return branch


@dataclass(slots=True)
class CandidatePinIndex:
    """Private mutable frontier. Only retain the result of fully consumed rows."""
    tree: tuple | bytes | None = None
    count: int = 0
    pending: set = field(default_factory=set)
    cold: set = field(default_factory=set)
    facts: dict = field(default_factory=dict)
    ids: Counter = field(default_factory=Counter)
    paths: Counter = field(default_factory=Counter)
    actions: dict = field(default_factory=dict)
    errors: dict = field(default_factory=dict)
    position: int = -1

    def fork(self):
        # Detached ledgers can settle in parallel. Published branches and facts are immutable.
        other = copy(self)
        for name in ("pending", "cold", "facts", "ids", "paths", "actions", "errors"):
            setattr(other, name, getattr(self, name).copy())
        return other

    def refresh(self, read, directory, header):
        """Only the new generation's changed identities can add/remove a position."""
        # 首次遍历只数项。按位置逐一查回唯一的 pos、row 正反关系，2N 项恰好用尽。
        removed, added = (None, [0]) if self.tree is None else ({}, {})
        tree = yield from _changed_tree(read, directory, header["root"], self.tree, "", removed, added)
        count = header["count"]
        size = added[0] if removed is None else self.count * 2 + len(added) - len(removed)
        if size != count * 2:
            raise ValueError("incomplete candidate identity/position index")
        for key in chain(removed, (key for key in added if key not in removed)) if removed is not None else ():
            # Do not hide a full cold-index fold in the last read of a slice.
            yield None
            before = removed.get(key)
            after = added.get(key)
            if key in removed and key in added and before == after:
                if key.startswith("pos/") or (
                    type(after.get("position")) is int and type(after["record"]["byte_length"]) is int
                ):
                    continue
            if key.startswith("pos/"):
                position = int(key[4:])
                if key != f"pos/{position}" or not 0 <= position < (count if key in added else self.count):
                    raise ValueError("invalid candidate position")
                self.pending.add(position)
            else:
                for item, bound in ((removed, self.count), (added, count)):
                    if key not in item:
                        continue
                    value = item[key]
                    if (type(value) is not dict or type(value.get("position")) is not int
                            or not 0 <= value["position"] < bound):
                        raise ValueError("invalid candidate row position")
                    self.pending.add(value["position"])
        self.pending.update(range(min(self.count, count), max(self.count, count)))
        # Cold archive files are mutable and separately bound. Always recheck them.
        self.pending.update(self.cold)
        self.tree, self.count = tree, count

    def lookup(self, position):
        def entry(key):
            route = iter(hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest())
            _, children, entries = _unpack(self.tree)
            while children:
                _, children, entries = _unpack(children[next(route)])
            return entries[key]

        identifier = entry("pos/" + str(position))
        row = entry("row/" + identifier)
        if not identifier or type(row["position"]) is not int or row["position"] != position:
            raise ValueError("candidate position index mismatch")
        return identifier, row["record"]

    def discard(self, position):
        ids, paths = self.facts.pop(position, ((), ()))
        for counter, values in ((self.ids, ids), (self.paths, paths)):
            for value in values:
                counter[value] -= 1
                if not counter[value]:
                    del counter[value]
        self.cold.discard(position)
        self.actions.pop(position, None)
        self.errors.pop(position, None)
        self.pending.discard(position)

    def record(self, pins, actions, errors, cold):
        self.discard(self.position)
        facts = tuple(pins.ids), tuple(pins.paths)
        previous = self.facts.get(self.position - 1)
        self.facts[self.position] = previous if previous == facts else facts
        self.ids.update(pins.ids)
        self.paths.update(pins.paths)
        if actions:
            self.actions[self.position] = tuple(actions)
        if errors:
            self.errors[self.position] = tuple(errors)
        if cold:
            self.cold.add(self.position)
