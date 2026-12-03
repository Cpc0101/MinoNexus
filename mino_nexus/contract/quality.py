"""Immutable quality assets use canonical JSON hashes and UTC timestamps."""
import hashlib
import json
from datetime import datetime, timezone


class QualityError(ValueError):
    def __init__(self, code, **detail):
        super().__init__(code)
        self.detail = {'reason_code': code, **detail}


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def bounded(value, maximum=4_000_000):
    if len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode()) > maximum:
        raise ValueError('quality_payload_too_large')
    return value
