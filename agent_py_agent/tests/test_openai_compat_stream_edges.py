"""OpenAI-compatible Chat wire cases from the rented-endpoint readiness review."""
from __future__ import annotations

import json
import urllib.error
from io import BytesIO

import pytest

from agent_py_agent.agent.backends.errors import (
    ProviderContextWindowError,
    ProviderRequestRejectedError,
)
from agent_py_agent.agent.backends.gateway_helpers import _runtime_http_error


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
