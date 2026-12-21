"""746 的正常回环速率夹具：每窗只在已有前台结束事实后交一张新工作单。"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from binascii import crc32
from collections import Counter, deque
from concurrent.futures import Future
from dataclasses import dataclass

from .gateway_heap_shape import CHILD_MARKER, ORDER_MARKER, Shape, native_sse


@dataclass(frozen=True)
class RateReceipt:
    outcome: str
    reply_matches: bool


def foreground_receipt(code, payload, expected):
    """只消费网关公开的前台结束事实；后台待办和完整结果不合并。"""
    if code != 200:
        return None
    status = payload.get("status")
    if status in ("done", "completed"):
        return RateReceipt(
            "done",
            bool(re.search(re.escape(expected) + r"(?![0-9])", json.dumps(payload, ensure_ascii=False))),
        )
    if status == "work_pending":
        work = payload.get("foreground_work")
        if (
            isinstance(work, dict)
            and work.get("foreground_ended") is True
            and work.get("work_pending") is True
        ):
            return RateReceipt("foreground_ended_background_pending", False)
    if status in ("failed", "cancelled", "canceled", "interrupted", "stopped"):
        return RateReceipt(status, False)
    return None


class Windows:
    """按窗口的观察状态，拒绝不发送同一条已失败输入。"""

    def __init__(self, count):
        self.pending = {}
        self.ordinals = [0] * count
        self.new = deque(range(count))
        self.ready = deque()
        self.rejected = deque()
        self.deferred = {}
        self.closes = Counter()
        self.nonterminal = Counter()
        self.acceptance = Counter()
        self.attempts = self.verified = self.max_inflight = 0
        self.result_reads = 0
        self.ramped = set()
        self.admitted_lanes = set()

    def following_wake(self, now, origin, interval):
        if self.ready:
            return now
        if self.new:
            return origin + len(self.ramped) * interval
        return None

    def next_order(self, now, origin, interval):
        if self.ready:
            lane = self.ready.popleft()
        elif self.new and now >= origin + len(self.ramped) * interval:
            lane = self.new.popleft()
            self.ramped.add(lane)
        else:
            return None
        order = self.ordinals[lane]
        self.ordinals[lane] += 1
        self.attempts += 1
        return order, lane

    def admitted(self, order, lane, code, response):
        state = response.get("status") or response.get("error_code")
        self.acceptance[f"{code}:{state}"] += 1
        if code == 202 and isinstance(response.get("request_id"), str) and response["request_id"]:
            self.pending[lane] = (response["request_id"], f"{order}/{lane}")
            self.admitted_lanes.add(lane)
            self.max_inflight = max(self.max_inflight, len(self.pending))
        elif code == 503:
            # 一次真实前台结束才补一个新订单。被拒那条不再发送，无满队列旋转。
            self.rejected.append(lane)

    def observe(self, lane, code, result, tag):
        self.result_reads += 1
        rid, key = self.pending[lane]
        status = foreground_receipt(code, result, f"{tag} {key}")
        if status is None:
            self.nonterminal[f"{code}:{result.get('status')}"] += 1
            return
        del self.pending[lane]
        self.closes[status.outcome] += 1
        self.verified += status.reply_matches
        if status.outcome == "foreground_ended_background_pending":
            self.deferred[rid] = key
        self.ready.append(lane)
        if self.rejected:
            self.ready.append(self.rejected.popleft())

    def verify_deferred(self, poll, tag):
        """冷却后逐读原 request_id，不追投，不把前台结单重复算成新一轮。"""
        states, matches = Counter(), 0
        for rid, key in self.deferred.items():
            code, result = poll(rid)
            s = foreground_receipt(code, result, f"{tag} {key}")
            states[f"{code}:{result.get('status')}"] += 1
            matches += bool(s and s.reply_matches)
        return dict(states), matches


def response_delay(body):
    # 固定映射；不会因进程的 Python hash seed 或调度先后改变同一请求的延迟档。
    return 1.0 + (crc32(body) % 9) * 0.25


def matched_delay(seed, request):
    """同工作单、同模型轮次用同一延迟；排除两侧独立生成的路径和 UUID。"""
    messages = request["messages"]
    marker, after = "protocol", 0
    for index in range(len(messages) - 1, -1, -1):
        block = messages[index]
        if block.get("role") != "user":
            continue
        text = Shape._text(block)
        matches = list(CHILD_MARKER.finditer(text)) or list(ORDER_MARKER.finditer(text))
        if matches:
            marker, after = matches[-1][0], index + 1
            break
    signature = [seed, marker, [m.get("role") for m in messages[after:]], request.get("stream")]
    return response_delay(json.dumps(signature).encode())


class PacingSSE:
    """同 PID 独立线程的多连接 SSE server；在事件循环上等模拟运输，不占模型工位。"""

    def __init__(self, prepare, *, delay_seed=None):
        self.prepare = prepare
        self.delay_seed = delay_seed
        self.ready = Future()
        self.counts = Counter()
        self.active = 0
        self.peak_active = 0
        self.completions = deque()
        self.worker = threading.Thread(target=self._serve, name="bench-rate-sse", daemon=True)
        self.worker.start()
        self.server_port = self.ready.result()

    def _serve(self):
        async def serve():
            self.loop = asyncio.get_running_loop()
            self.quit = asyncio.Event()
            async with await asyncio.start_server(self._connection, "127.0.0.1", 0, backlog=128) as server:
                self.ready.set_result(server.sockets[0].getsockname()[1])
                await self.quit.wait()

        try:
            asyncio.run(serve())
        except OSError as error:
            if self.ready.done():
                raise
            self.ready.set_exception(error)

    def stop(self):
        self.loop.call_soon_threadsafe(self.quit.set)
        self.worker.join()

    def phases(self):
        # 只从岔出的 SSE 线程读取合成计数，不接触网关任务、内存对象或凭据。
        return {
            "stream_ready_counts": dict(self.counts),
            "provider_streams_active": self.active,
            "provider_streams_peak": self.peak_active,
        }

    async def _connection(self, reader, writer):
        started = False
        begin = 0
        try:
            line = await reader.readline()
            if not line:
                return
            method, path, _ = line.decode("ascii").strip().split(" ")
            headers = {}
            while (line := await reader.readline()) != b"\r\n":
                if not line:
                    raise ValueError("incomplete request headers from local gateway")
                k, v = line.decode("ascii").split(":", 1)
                headers[k.casefold()] = v.strip()
            if method == "GET" and path == "/v1/models":
                body = json.dumps(
                    {"object": "list", "data": [{"id": "local-echo", "object": "model"}]}
                ).encode()
                self._headers(writer, len(body), "application/json")
                writer.write(body)
                await writer.drain()
                return
            if method != "POST" or path != "/v1/chat/completions":
                raise ValueError("unexpected URL in isolated model fixture")
            body = await reader.readexactly(int(headers["content-length"]))
            request = json.loads(body)
            seconds = (response_delay(body) if self.delay_seed is None
                       else matched_delay(self.delay_seed, request))
            del body
            reply, message, reason = self.prepare(request)
            stream = bool(request.get("stream"))
            del request
            begin = time.monotonic()
            started = True
            self.active += 1
            self.peak_active = max(self.peak_active, self.active)
            self.counts["started"] += 1
            if stream:
                payload = [b"data: " + self._json(x) + b"\n\n" for x in native_sse(message, reason)]
                payload.append(b"data: [DONE]\n\n")
                self._headers(writer, sum(map(len, payload)), "text/event-stream")
                await writer.drain()
                for i, part in enumerate(payload, 1):
                    elapsed = time.monotonic() - begin
                    await asyncio.sleep(max(0.0, seconds * i / len(payload) - elapsed))
                    writer.write(part)
                    await writer.drain()
                self.counts["sse_finished"] += 1
            else:
                packet = self._json(reply)
                await asyncio.sleep(seconds)
                self._headers(writer, len(packet), "application/json")
                writer.write(packet)
                await writer.drain()
                self.counts["json_finished"] += 1
            self.completions.append((time.monotonic(), int((time.monotonic() - begin) * 1000)))
        except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError) as exc:
            self.counts["connection_" + type(exc).__name__] += 1
        finally:
            if started:
                self.active -= 1
            writer.close()

    @staticmethod
    def _json(x):
        return json.dumps(x, ensure_ascii=True).encode()

    @staticmethod
    def _headers(writer, size, kind):
        writer.write(
            f"HTTP/1.1 200 OK\r\nContent-Type: {kind}\r\nContent-Length: {size}\r\nConnection: close\r\n\r\n".encode()
        )

    def sample_completions(self, origin):
        """分段推进已消费的本机 wire 时间/延迟，避免为数速率给夹具新建大缓存。"""
        out = []
        while True:
            try:
                t, d = self.completions.popleft()
            except IndexError:
                break
            out.append((int((t - origin) // 60), d))
        return out
