"""真实网关的阶梯合成工作单，非产品配置；不读已有用户历史。"""

from __future__ import annotations

import json
import re
import shlex
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

SHAPES = ("control", "history", "children", "output", "large-db")
ORDER_MARKER = re.compile(r"heap743-work=(\d+)/(\d+);")
CHILD_MARKER = re.compile(r"heap743-child=(\d+)/(\d+)/(\d+);")
HISTORY_MARKER = "heap743-historical-note:"
TAG = "bench743-complete"


@dataclass
class Receipt:
    key: str
    index: int
    head: str
    tail: str
    source_bytes: int
    tool: str = "read_file"


def _paragraph(label: str, total: int, last: str = "") -> str:
    middle = ("Ring 019 board lemon oak 27, sample parts inspected and recorded. " * 2).strip() + "\n"
    return (
        label
        + "\n"
        + (middle * (total // len(middle) + 1))[: total - len(label) - len(last) - 2]
        + "\n"
        + last
    )


def native_sse(message, reason, usage=None):
    """一个普通 Chat SSE 回包。参数与正文分片，结束原因不混在首个增量。"""
    for i, call in enumerate(message.get("tool_calls", ())):
        fn = call["function"]
        args = fn["arguments"]
        for start in range(0, len(args), 48):
            function = {"arguments": args[start : start + 48]}
            delta = {"index": i, "function": function}
            if start == 0:
                delta.update(id=call["id"], type="function")
                function["name"] = fn["name"]
            yield {
                "id": "bench743",
                "choices": [{"index": 0, "delta": {"tool_calls": [delta]}, "finish_reason": None}],
            }
    content = message.get("content") or ""
    for i in range(0, len(content), 41):
        yield {
            "id": "bench743",
            "choices": [{"index": 0, "delta": {"content": content[i : i + 41]}, "finish_reason": None}],
        }
    event = {"id": "bench743", "choices": [{"index": 0, "delta": {}, "finish_reason": reason}]}
    if usage is not None:
        event["usage"] = usage
    yield event


class Shape:
    def __init__(self, name: str, windows: int, workspace: Path):
        self.level = SHAPES.index(name)
        self.name, self.windows = name, windows
        self.workspace = workspace
        self.orders = workspace / "heap743-orders"
        self.orders.mkdir()
        self.ids: dict[int, str] = {}
        self.stats = Counter()
        self.errors = Counter()
        self.history_low = self.history_high = None
        self.history_wire_bytes_high = 0
        self.history_80_90k = 0
        self.receipts = {}
        self.seen: dict[str, set[int]] = {}
        self.offered: set[str] = set()
        self.created: set[str] = set()
        self.child_step = Counter()
        self.parent_rounds = Counter()
        self.parent_verified: dict[str, int] = {}
        self.call_no = 0

    def seed_histories(self, store_root: Path, owner):
        if not self.level:
            return
        store = ConversationStore(store_root)
        # 16 条既有真实消息通过产品写盘，约 256 KB；与短的新用户请求分开。
        # 必须在回环 provider 的实际 messages 重数，不能用磁盘尺寸代称模型收到的上下文。
        for lane in range(self.windows):
            # /ask 的 conversation_id 是渠道绑定，不是强迫宿主使用猜测出的 thread_id。
            # 本夹具只发新网关自己签的 token，不加身份头；原客户端默认身份为 admin/chat。
            thread = store.threads.get_or_create(
                {
                    "canonical_user_id": "admin",
                    "channel_user_id": "admin",
                    "channel": "chat",
                    "channel_conversation_id": self.conversation(lane),
                    "title": f"Synthetic fixture {lane:02}",
                    "workspace_root": str(self.workspace),
                    "cwd": str(self.workspace),
                    "owner_id": owner.owner_id,
                    "owner_home": str(owner.owner_home_dir),
                    "runtime_workspace_roots": (str(self.workspace),),
                }
            )
            self.ids[lane] = thread.thread_id
            for i in range(16):
                content = _paragraph(f"{HISTORY_MARKER}{lane:02}:{i:02}", 15939)
                store.messages.append(
                    {
                        "thread_id": thread.thread_id,
                        "role": ("user", "assistant")[i % 2],
                        "content": content,
                        "channel": "chat",
                    }
                )
                self.stats["history_seed_bytes"] += len(content)

    def _file(self, key, index, length):
        ident = key.replace("/", "-")
        head, tail = f"heap743-{ident}-{index}-head", f"heap743-{ident}-{index}-tail"
        path = self.orders / f"{ident}-{index}.txt"
        text = _paragraph(head, length, tail)
        with path.open("x") as f:
            f.write(text)
        return path, Receipt(key, index, head, tail, len(text))

    def _child_note(self, key, index):
        path, receipt = self._file("child-" + key, index, 198)
        return path, receipt

    @staticmethod
    def conversation(lane):
        return f"heap743-c{lane}"

    def make_order(self, wave, lane):
        key = f"{wave}/{lane}"
        total = self.tool_count(wave, lane)
        files = []
        for i in range(total):
            large = (20_000, 65_000, 121_000, 199_000)[(lane + i) % 4] if self.level >= 3 else 320
            path, _ = self._file(key, i, large)
            files.append(path.name)
        self.stats["work_orders"] += 1
        return f"heap743-work={key}; read the local synthetic files: {', '.join(files)}."

    @staticmethod
    def tool_count(wave, lane):
        return 1 + (wave + lane) % 4

    def _existing(self, key, index, size):
        ident = key.replace("/", "-")
        path = self.orders / f"{ident}-{index}.txt"
        return path, Receipt(
            key, index, f"heap743-{ident}-{index}-head", f"heap743-{ident}-{index}-tail", size
        )

    def _call(self, name, args, receipt=None):
        self.call_no += 1
        call_id = f"heap743_call_{self.call_no}"
        if receipt is not None:
            self.receipts[call_id] = receipt
        return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}

    @staticmethod
    def _text(block):
        value = block.get("content", "")
        if isinstance(value, str):
            return value
        return (
            "\n".join(x.get("text", "") for x in value if isinstance(x, dict))
            if isinstance(value, list)
            else ""
        )

    def _collect(self, key, messages):
        seen = self.seen.setdefault(key, set())
        for m in messages:
            if m.get("role") != "tool":
                continue
            r = self.receipts.get(m.get("tool_call_id"))
            if r is None or r.key != key or r.index in seen:
                continue
            t = self._text(m)
            if r.head in t:
                seen.add(r.index)
                self.stats["verified_tool_results"] += 1
                raw = len(t.encode())
                self.stats["visible_result_bytes"] += raw
                if 20_000 <= raw <= 210_000:
                    self.stats["long_result_count"] += 1
                    self.stats["long_result_bytes"] += raw
                    self.stats["long_" + r.tool + "_count"] += 1
                self.stats["max_result_bytes"] = max(self.stats["max_result_bytes"], raw)
                if r.tail in t:
                    self.stats["full_results"] += 1
                    self.stats["full_input_file_bytes_verified"] += r.source_bytes
                else:
                    self.stats["truncated_results"] += 1
            else:
                self.errors.update(
                    re.findall(r"\b(?:TOOL|FILESYSTEM|SHELL|PATH|COMMAND|APPROVAL)_[A-Z0-9_]+\b", t)[:3]
                )
        return seen

    def _child(self, key, names, msgs):
        self.stats["child_model_turns"] += 1
        seen = self._collect("child-" + key, msgs)
        step = self.child_step[key]
        if step == 2:
            if len(seen) == 2 and key not in self.created:
                self.created.add(key)
                self.stats["child_3_turns_with_tools"] += 1
            return {
                "content": "Synthetic local child work finished."
                if len(seen) == 2
                else "Synthetic tool result absent."
            }
        if "read_file" not in names:
            self.stats["child_tool_unavailable"] += 1
            return {"content": "Synthetic child read tool not offered."}
        self.child_step[key] += 1
        path, receipt = self._child_note(key, step)
        return {"tool_calls": [self._call("read_file", {"path": str(path)}, receipt)]}

    def dispatch(self, names, messages):
        """在真实请求内容有本实验的结构化编号时生成唯一的下一步，其他请求留给旧夹具正常协商。"""
        texts = [self._text(m) for m in messages if m.get("role") == "user"]
        child = [match for t in texts for match in CHILD_MARKER.finditer(t)]
        if child:
            return self._child("/".join(child[-1].groups()), names, messages)
        order = [match for t in texts for match in ORDER_MARKER.finditer(t)]
        if not order:
            self.stats["unclassified_shape_requests"] += 1
            return None
        wave, lane = (int(i) for i in order[-1].groups())
        key = f"{wave}/{lane}"
        # 只统计真正被发到 provider 的历史，不计系统提示、工具说明或当前输入。
        prior = [
            self._text(m)
            for m in messages
            if HISTORY_MARKER in self._text(m) and m.get("role") in ("user", "assistant")
        ]
        if prior:
            tokens = estimate_tokens(prior)
            self.history_low = tokens if self.history_low is None else min(tokens, self.history_low)
            self.history_high = tokens if self.history_high is None else max(tokens, self.history_high)
            self.history_wire_bytes_high = max(
                self.history_wire_bytes_high, sum(len(v.encode()) for v in prior)
            )
            self.history_80_90k += 80_000 <= tokens <= 90_000
        self.stats["parent_model_turns"] += 1
        need = self.tool_count(wave, lane)
        seen = self._collect(key, messages)
        if key not in self.offered and "read_file" in names:
            self.offered.add(key)
            calls = []
            for i in range(need):
                size = (20_000, 65_000, 121_000, 199_000)[(lane + i) % 4] if self.level >= 3 else 320
                path, receipt = self._existing(key, i, size)
                if self.level >= 3 and lane == 0 and i == 0 and "run_command" in names:
                    # 只读取本实验自己生成的无害文本；保持 CLI 自带权限/沙盒和盖章行为。
                    calls.append(
                        self._call(
                            "run_command",
                            {
                                "command": "/bin/cat " + shlex.quote(str(path)),
                                "working_dir": str(self.workspace),
                            },
                            replace(receipt, tool="run_command"),
                        )
                    )
                    self.stats["shell_calls"] += 1
                else:
                    calls.append(self._call("read_file", {"path": str(path), "max_chars": size}, receipt))
                    self.stats["read_calls"] += 1
                self.stats["source_bytes_offered"] += size
            return {"tool_calls": calls}
        if len(seen) != need:
            return {"content": "Synthetic fixture missing one or more tool results."}
        if key not in self.parent_verified:
            self.parent_rounds[lane] += 1
            self.parent_verified[key] = self.parent_rounds[lane]
        if (
            self.level >= 2
            and self.parent_verified[key] % 3 == 0
            and "create_subagents" in names
            and key not in self.created
        ):
            self.created.add(key)
            self.stats["create_subagents"] += 1
            count = 4 + lane % 5
            self.stats["requested_workers"] += count
            items = [
                {
                    "goal": f"heap743-child={key}/{j}; verify two local synthetic notes and report the result.",
                    "delegation_constraints": {"permitted_tools": ["read_file"]},
                }
                for j in range(count)
            ]
            return {"tool_calls": [self._call("create_subagents", {"items": items})]}
        self.stats["matching_parent_responses"] += 1
        return {"content": f"{TAG} {key}"}

    def summary(self):
        return {
            "shape": self.name,
            "shape_counts": dict(self.stats),
            "shape_tool_code_observations": dict(self.errors),
            "history_model_estimate_lo": self.history_low,
            "history_model_estimate_hi": self.history_high,
            "history_model_80_90k_calls": self.history_80_90k,
            "history_model_max_raw_bytes": self.history_wire_bytes_high,
            "fixture_ref_entries": len(self.receipts),
            "fixture_result_sets": len(self.seen),
        }
