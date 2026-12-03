"""Normalize retry delays without replaying or scheduling an operation."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math


def retry_seconds(value, default=2):
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        try:
            stamp = parsedate_to_datetime(str(value))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            seconds = (stamp - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return default
    return max(1, math.ceil(seconds)) if math.isfinite(seconds) and seconds >= 0 else default


def retry_hint(data, default=2, depth=0):
    if depth > 8 or not isinstance(data, dict):
        return default
    for key in ('retry_after', 'retry_after_sec', 'retry_after_seconds'):
        if data.get(key) is not None:
            return retry_seconds(data[key], default)
    for key in ('detail', 'data', 'error'):
        if isinstance(data.get(key), dict):
            found = retry_hint(data[key], None, depth + 1)
            if found is not None:
                return found
    return default
