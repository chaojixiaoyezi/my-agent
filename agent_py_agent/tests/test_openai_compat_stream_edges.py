"""OpenAI-compatible Chat wire cases from the rented-endpoint readiness review."""
from __future__ import annotations

import json
import urllib.error
from io import BytesIO

import pytest

from agent_py_agent.agent.backends.base import BackendOptions
from agent_py_agent.agent.backends.errors import (
    ProviderContextWindowError,
    ProviderRequestRejectedError,
    ProviderResponseError,
)
from agent_py_agent.agent.backends.gateway_helpers import _runtime_http_error
from agent_py_agent.agent.backends.openai_chat import OpenAICompatibleBackend


@pytest.mark.parametrize(("message", "expected"), [
    pytest.param(
        "The decoder prompt (length 65546) is longer than the maximum model length of 65536. "
        "Make sure that `max_model_len` is no smaller than the number of text tokens.",
        ProviderContextWindowError, id="vllm-decoder",
    ),
    pytest.param(
        "This model's maximum context length is 32768 tokens and your request has 23138 input tokens "
        "with 32000 requested output tokens.",
        ProviderContextWindowError, id="vllm-input-plus-output",
    ),
    pytest.param(
        "Input length (160062 tokens) exceeds the maximum allowed length (59862 tokens).",
        ProviderContextWindowError, id="sglang-input",
    ),
    pytest.param(
        "request (783236 tokens) exceeds the available context size (262144 tokens), try increasing it",
        ProviderContextWindowError, id="llama-cpp",
    ),
    pytest.param(
        "The specified model has an invalid max_model_len setting.",
        ProviderRequestRejectedError, id="unrelated-config-error",
    ),
])
def test_http_400_overflow_classifies_provider_diagnostic(message, expected):
    payload = {"error": {"message": message, "type": "BadRequestError", "code": 400}}
    error = urllib.error.HTTPError(
        "https://provider.example/v1/chat/completions", 400, "Bad Request", None,
        BytesIO(json.dumps(payload).encode()),
    )
    result = _runtime_http_error(error)
    assert isinstance(result, expected)
    assert result.status_code == 400
    assert message in str(result)


def _backend(*, stream=True):
    return OpenAICompatibleBackend(BackendOptions(
        api_base="https://provider.example/v1", api_key="fixture", model_name="fixture-model",
        max_tokens=1024, stream_enabled=stream,
    ))


def _sse(*frames):
    def events(*_args):
        for frame in frames:
            yield json.dumps(frame)
        yield "[DONE]"
    return events


def _chunk(delta, *, stop=None):
    return {"choices": [{"delta": delta, "finish_reason": stop}]}


@pytest.mark.parametrize("wrapped", [False, True], ids=["flat", "wrapped"])
def test_sse_error_cannot_commit_partial_answer(wrapped):
    backend = _backend()
    failure = {"object": "error", "type": "InternalServerError", "code": 500, "message": "engine aborted request"}
    backend.request_stream_iter = _sse(_chunk({"content": "partial "}), {"error": failure} if wrapped else failure)

    seen = []
    with pytest.raises(ProviderResponseError, match="engine aborted request") as caught:
        backend.generate("fixture", on_chunk=seen.append)
    assert "".join(seen) == "partial "
    assert caught.value.error_code == "MODEL_RESPONSE_FAILED"
    assert caught.value.details["provider_error"] == {
        "type": "InternalServerError", "code": "500", "message": "engine aborted request",
    }


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
def test_leading_inline_thinking_is_separate_from_visible_content(stream):
    backend = _backend(stream=stream)
    pieces = ("<thi", "nk>\nfixture ", "thinking\n</th", "ink>\n\nVisible ", "answer.")
    backend.request_json = lambda *_: {
        "choices": [{"message": {"content": "".join(pieces)}, "finish_reason": "stop"}],
    }
    backend.request_stream_iter = _sse(*(_chunk({"content": part}) for part in pieces), _chunk({}, stop="stop"))
    observations = []

    class Thinking:
        def __call__(self, text):
            observations.append(("thinking", text))

        def complete(self, text):
            observations.append(("complete", text))

    def show(text):
        observations.append(("visible", text))

    result = backend.generate("fixture", on_chunk=show, on_thinking_delta=Thinking())
    assert result.text == "Visible answer."
    assert result.assistant_content_blocks == [
        {"type": "thinking", "thinking": "\nfixture thinking\n"},
        {"type": "text", "text": "Visible answer."},
    ]
    if stream:
        assert "".join(text for kind, text in observations if kind == "visible") == result.text
        assert "".join(text for kind, text in observations if kind == "thinking") == "\nfixture thinking\n"
        assert [text for kind, text in observations if kind == "complete"] == ["\nfixture thinking\n"]
        assert [kind for kind, _ in observations].index("complete") < [kind for kind, _ in observations].index("visible")
