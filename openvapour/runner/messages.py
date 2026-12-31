"""Protocol 2. Keep raw evidence tags distinct from ordinary numbers.

The codec accepts JSON booleans. Each engine's request and reply schemas
determine which fields allow booleans, numbers or tagged raw evidence.
"""

import json
import math
from typing import Any

from .failures import ProtocolError, _validate_failure

MAX_LINE_BYTES = 16 * 1024 * 1024


def ready(engine_version: str, datafile_fingerprint: str) -> dict:
    """Build the expected or actually loaded identity."""
    if not all(isinstance(s, str) and s for s in (engine_version, datafile_fingerprint)):
        raise ProtocolError("missing engine version or data fingerprint")
    return {
        "protocol_version": 2,
        "engine_version": engine_version,
        "datafile_fingerprint": datafile_fingerprint,
    }


def evidence_number(value: float) -> float | dict:
    """Tag nonfinite raw observations without changing finite values."""
    if type(value) not in (int, float):
        raise ProtocolError("expected a number")
    return value if math.isfinite(value) else {"nonfinite": str(value)}


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f'duplicate JSON field {key!r}')
        value[key] = item
    return value


def _validate(value):
    # Never let JSON coerce keys to strings or bool pass as an integer.
    if isinstance(value, dict):
        if "nonfinite" in value and (
            len(value) != 1 or value["nonfinite"] not in ("nan", "inf", "-inf")
        ):
            raise ProtocolError("invalid nonfinite tag")
        for key, item in value.items():
            if not isinstance(key, str):
                raise ProtocolError("expected string key")
            _validate(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate(item)
    elif type(value) in (int, float):
        if not math.isfinite(value):
            raise ProtocolError("untagged nonfinite number")
    elif value is not None and not isinstance(value, (str, bool)):
        raise ProtocolError(f"unexpected {type(value).__name__}")


def _validate_message(message):
    if not isinstance(message, dict):
        raise ProtocolError("expected an object")
    _validate(message)
    if set(message) == {"startup_failure"}:
        _validate_failure(message["startup_failure"])
    elif "protocol_version" in message:
        if type(message["protocol_version"]) is not int or message != ready(
            message.get("engine_version"), message.get("datafile_fingerprint")
        ):
            raise ProtocolError("invalid READY")
    elif type(message.get("id")) is not int or message["id"] < 1 or len(message) != 2:
        raise ProtocolError("invalid message id or body")
    elif "failure" in message:
        _validate_failure(message["failure"])
    elif not any(isinstance(message.get(k), dict) for k in ("request", "reply")):
        raise ProtocolError("expected request, reply or failure object")


def encode_line(message: dict, max_line_bytes: int = MAX_LINE_BYTES) -> bytes:
    """Encode one message including the terminating newline in the limit."""
    try:
        _validate_message(message)
        line = json.dumps(
            message, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8") + b"\n"
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise ProtocolError(f"invalid outgoing message: {exc}") from exc
    if len(line) > max_line_bytes:
        raise ProtocolError(f"line exceeds {max_line_bytes} bytes")
    return line


def decode_line(line: bytes, max_line_bytes: int = MAX_LINE_BYTES) -> dict:
    """Decode exactly one complete UTF-8 message."""
    if len(line) > max_line_bytes:
        raise ProtocolError(f"line exceeds {max_line_bytes} bytes")
    if not line.endswith(b"\n") or line.count(b"\n") != 1:
        raise ProtocolError("expected one complete line")
    try:
        message = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_json_object)
        _validate_message(message)
    except (ValueError, OverflowError, RecursionError) as exc:
        raise ProtocolError(f"invalid incoming message: {exc}") from exc
    return message
