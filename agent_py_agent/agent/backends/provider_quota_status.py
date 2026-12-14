"""One read-only MiniMax subscription status check, never an inference or a model-list probe."""
from __future__ import annotations

import math
import re
import time

# MiniMax-AI/cli: src/client/endpoints.ts, config/schema.ts (incl. v1.0.15),
# types/api.ts, utils/quota.ts. Match the *configured* origin; never try another region.
_ORIGIN = re.compile(r"(https://api\.(?:minimax\.io|minimax\.cn|minimaxi\.com))(/[^?#]*)?")


def positive_seconds(value):
    if isinstance(value, bool):
        return 0.0
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return value if math.isfinite(value) and value > 0 else 0.0


def quiet_delay(header, details):
    # Retry-After is a minimum silence period, not just a prediction of plan renewal.
    delay = positive_seconds(header)
    for _ in range(3):
        if not isinstance(details, dict):
            break
        delay = max(delay, positive_seconds(details.get("retry_after_seconds")))
        details = details.get("provider_error", details.get("error", details.get("base_resp")))
    return delay


def status_origin(config):
    if (getattr(config, "model_auth_ref", None) or getattr(config, "model_custom_headers", None)
            or getattr(config, "model_session_header", None)):
        return ""
    # Only an explicitly configured subscription route. Never request another key,
    # send a pay-as-you-go key, query a proxy, or follow redirects.
    key = getattr(config, "api_key", "")
    model = getattr(config, "model_name", "")
    if not (isinstance(key, str) and key.startswith("sk-cp-") and isinstance(model, str)
            and model.startswith("MiniMax-M")):
        return ""
    base = getattr(config, "api_base", "")
    match = _ORIGIN.fullmatch(base.rstrip("/")) if isinstance(base, str) else None
    if not match:
        return ""
    prefix = match.group(2) or ""
    if config.model_backend == "anthropic_compatible" and prefix in {
        "/anthropic", "/anthropic/v1", "/anthropic/v1/messages",
    }:
        return match.group(1)
    if config.model_backend == "openai_compatible" and prefix in {"", "/v1", "/v1/chat/completions"}:
        return match.group(1)
    return ""


def _positive_window(row, period, now_ms):
    # usage_count has changed meaning between API versions. Neither an empty 200
    # nor an ambiguous count is affirmative evidence of remaining quota.
    status = row.get(f"current_{period}_status")
    if type(status) is not int:
        return False
    if period == "weekly" and status == 3:  # documented unlimited weekly window
        return True
    prefix = "weekly_" if period == "weekly" else ""
    start, end = row.get(prefix + "start_time"), row.get(prefix + "end_time")
    percent = row.get(f"current_{period}_remaining_percent")
    total = row.get(f"current_{period}_total_count")
    return (status == 1 and type(total) is int and total > 0 and type(percent) in (int, float)
            and 0 < percent <= 100 and type(start) is int and type(end) is int and start <= now_ms < end)


def status_healthy(data, model, now=None):
    now = time.time() if now is None else now
    if not isinstance(data, dict) or data.get("error") is not None:
        return False
    base = data.get("base_resp")
    rows = data.get("model_remains")
    if not (isinstance(base, dict) and type(base.get("status_code")) is int and base["status_code"] == 0
            and isinstance(rows, list) and all(isinstance(row, dict) for row in rows)):
        return False
    matches = [row for row in rows if row.get("model_name") == model]
    return len(matches) == 1 and all(
        _positive_window(matches[0], period, now * 1000) for period in ("interval", "weekly")
    )
