
"""归档日期与时间转换。"""

from __future__ import annotations

from datetime import date, datetime, timezone


def _date_key(created_at: str | int | float | None) -> str:
    """Convert an optional timestamp-like value into a daily archive key."""
    parsed = _coerce_datetime(created_at)
    if parsed is None:
        return date.today().isoformat()
    return parsed.date().isoformat()


def _coerce_datetime(value: str | int | float | None) -> datetime | None:
    """Safely coerce a caller timestamp into a timezone-aware datetime."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            return datetime.combine(date.fromisoformat(text[:10]), datetime.min.time())
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed
