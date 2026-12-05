from __future__ import annotations

import random

import pytest

from agent_py_agent.agent.tooling.host_output_redaction import HostOutputStreamRedactor


class _ReferenceAhoRedactor:
    """原版纯 Python Aho-Corasick 流路径，作为新 C 正则路径的差分基准。"""

    def __init__(self, secrets: tuple[str, ...]) -> None:
        self.matcher = HostOutputStreamRedactor(secret_values=secrets)
        self.projector = HostOutputStreamRedactor()
        self.state = 0
        self.pending: list[int] = []
        self.masked_suffix = 0

    def feed(self, chunk: bytes) -> bytes:
        output = bytearray()
        for byte in chunk:
            while self.state and byte not in self.matcher._edges[self.state]:
                self.state = self.matcher._failure[self.state]
            self.state = self.matcher._edges[self.state].get(byte, 0)
            self.pending.append(byte)
            matched = self.matcher._matches[self.state]
            if matched:
                start = (len(self.pending) - 1 if self.masked_suffix >= matched - 1
                         else max(0, len(self.pending) - matched))
                for index in range(start, len(self.pending)):
                    if self.pending[index] not in (10, 13):
                        self.pending[index] = 42
                self.masked_suffix = max(matched, self.masked_suffix + 1)
            else:
                self.masked_suffix = 0
            count = len(self.pending) - self.matcher._depth[self.state]
            if count:
                output.extend(self.pending[:count])
                del self.pending[:count]
                self.masked_suffix = min(self.masked_suffix, len(self.pending))
        return self.projector._generic_feed(bytes(output))

    def finish(self) -> bytes:
        tail = bytes(byte if byte in (10, 13) else 42 for byte in self.pending)
        self.pending.clear()
        self.state = 0
        return self.projector._generic_feed(tail, final=True)


def _run(factory, data: bytes, chunk_sizes: list[int]) -> bytes:
    redactor = factory()
    output = bytearray()
    output.extend(redactor.feed(b""))
    offset = 0
    size_index = 0
    while offset < len(data):
        size = chunk_sizes[size_index % len(chunk_sizes)]
        output.extend(redactor.feed(data[offset:offset + size]))
        offset += size
        size_index += 1
    output.extend(redactor.finish())
    return bytes(output)


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 7, 64, 4096, 65536])
def test_regex_stream_matches_reference_for_overlaps_unicode_and_tail(chunk_size: int) -> None:
    rng = random.Random(41052)
    random_text = "".join(rng.choice("abcxyz中文日志0123456789") for _ in range(2400))
    cases = (
        (
            ("abc", "bcd", "abcdef", "bcde", "a", "ab", "bc", "c"),
            "pre abcdef bcd abcX bcde\nabc\r\nend ab" + random_text,
        ),
        (("secret", "secret-long", "long", "aaaa", "aaa", "aa"),
         "secret-long|secret|aaaaaa|tail secre"),
        (("terminal-secret", "terminal"), "log ends with terminal-secret"),
        (("密钥-甲", "中文Token", "key"),
         "构建日志中文Token在此，密钥-甲分块跨界，随后key及未完成密"),
        ((), "普通构建输出\n" + random_text + "\n"),
        (("secret",), ""),
        (("x" * 4096, "prefix-credential"), "x" * 4100 + "prefix-cred"),
    )
    for secrets, text in cases:
        data = text.encode("utf-8")
        sizes = [chunk_size]
        if chunk_size == 65536:
            sizes = [max(1, len(data))]
        expected = _run(lambda: _ReferenceAhoRedactor(secrets), data, sizes)
        actual = _run(lambda: HostOutputStreamRedactor(secret_values=secrets), data, sizes)
        assert actual == expected


def test_regex_stream_matches_reference_for_deterministic_random_cut_boundaries() -> None:
    secrets = ("token-A", "token-ABCD", "BC", "中文凭据", "cccccc")
    data = ("build-start 中文凭据 token-ABCD ccccccc\n" * 700 + "unfinished token-").encode()
    rng = random.Random(7731)
    cut_sizes = [rng.randint(1, 113) for _ in range(47)]

    expected = _run(lambda: _ReferenceAhoRedactor(secrets), data, cut_sizes)
    actual = _run(lambda: HostOutputStreamRedactor(secret_values=secrets), data, cut_sizes)

    assert actual == expected


def test_no_secret_and_empty_chunk_fast_path_preserve_output() -> None:
    redactor = HostOutputStreamRedactor()
    assert redactor.feed(b"") == b""
    assert redactor.feed(b"plain output\n") == b"plain output\n"
    assert redactor.finish() == b""
