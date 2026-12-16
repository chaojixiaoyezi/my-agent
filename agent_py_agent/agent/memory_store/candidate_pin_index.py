"""Per-projection proof of the position/identity sub-index of a sealed candidate ledger.

Only authenticated branch identities, row references and pin contributions are
retained. Never keep an editable candidate or an earlier ledger's raw bytes.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from copy import copy
from dataclasses import dataclass, field
from itertools import chain


@dataclass(frozen=True, slots=True)
class _Branch:
    seal: dict
    children: dict
    entries: dict


def _changed_tree(read, directory, reference, previous, prefix, removed, added):
    """Compare at the same trie route. Only reopen changed branches, including splits."""
    if reference is None and previous is None:
        return None
    children, entries = {}, {}
    if reference is not None:
        if type(reference) is not dict or set(reference) != {"ref", "maximum"}:
            raise ValueError("invalid candidate root")
        seal = reference["ref"]
        if (type(seal) is not dict or type(seal.get("byte_length")) is not int
                or type(seal.get("sha256")) is not str or type(seal.get("ref")) is not str):
            raise ValueError("invalid candidate root seal")
        if previous is not None and seal == previous.seal:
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
    old = previous.children if previous else {}
    if previous:
        removed.update(previous.entries)
    added.update(entries)
    branches = {}
    for digit in old.keys() | children.keys():
        branch = yield from _changed_tree(read, directory, children.get(digit), old.get(digit),
                                          prefix + digit, removed, added)
        if branch is not None:
            branches[digit] = branch
    return None if reference is None else _Branch(reference["ref"], branches, entries)


@dataclass(slots=True)
class CandidatePinIndex:
    """Private mutable frontier. Only retain the result of fully consumed rows."""
    tree: _Branch | None = None
    count: int = 0
    entries: dict = field(default_factory=dict)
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
        for name in ("entries", "pending", "cold", "facts", "ids", "paths", "actions", "errors"):
            setattr(other, name, getattr(self, name).copy())
        return other

    def refresh(self, read, directory, header):
        """Only the new generation's changed identities can add/remove a position."""
        removed, added = {}, {}
        tree = yield from _changed_tree(read, directory, header["root"], self.tree, "", removed, added)
        count = header["count"]
        if len(self.entries) + len(added) - len(removed) != count * 2:
            raise ValueError("incomplete candidate identity/position index")
        for key in chain(removed, (key for key in added if key not in removed)):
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
            if key in added:
                self.entries[key] = after
            else:
                del self.entries[key]
        self.pending.update(range(min(self.count, count), max(self.count, count)))
        # Cold archive files are mutable and separately bound. Always recheck them.
        self.pending.update(self.cold)
        self.tree, self.count = tree, count

    def lookup(self, position):
        identifier = self.entries["pos/" + str(position)]
        row = self.entries["row/" + identifier]
        if not identifier or row["position"] != position:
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
        self.facts[self.position] = tuple(pins.ids), tuple(pins.paths)
        self.ids.update(pins.ids)
        self.paths.update(pins.paths)
        if actions:
            self.actions[self.position] = tuple(actions)
        if errors:
            self.errors[self.position] = tuple(errors)
        if cold:
            self.cold.add(self.position)
