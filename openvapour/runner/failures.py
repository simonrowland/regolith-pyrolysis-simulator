"""Transport failures terminate the stream. A native refusal is a complete reply."""

import traceback


class RunnerError(RuntimeError):
    """Diagnostics are attached after cleanup, including late stderr."""

    stage: str
    returncode: int | None = None
    signal: int | None = None
    stderr: str = ""
    cleanup_ok: bool = True


class MissingProgram(RunnerError):
    """The selected executable does not exist."""


class StartupError(RunnerError):
    """Launch or engine initialization failed."""


class ProtocolError(RunnerError):
    """An invalid frame, identity or message."""


class RunnerTimeout(RunnerError):
    """The startup or call budget expired."""


class RunnerDied(RunnerError):
    """The process or its communication channel died."""


class NativeError(Exception):
    """Original engine exception metadata, without importing its class."""

    def __init__(self, failure):
        self.native_type = failure["type"]
        self.message = failure["message"]
        self.disposition = failure["disposition"]
        self.code = failure["code"]
        self.details = failure["details"]
        self.evidence = failure["evidence"]
        self.traceback = failure["traceback"]
        super().__init__(self.message)


def _native_failure(exc):
    return {
        "type": type(exc).__name__,
        "message": str(exc),
        "disposition": getattr(exc, "failure_disposition", None),
        "code": getattr(exc, "code", None),
        "details": getattr(exc, "details", None),
        "evidence": getattr(exc, "evidence", []),
        "traceback": traceback.format_exc(),
    }


def _validate_failure(body):
    if (
        not isinstance(body, dict)
        or set(body) != {"type", "message", "disposition", "code", "details", "evidence", "traceback"}
        or not all(isinstance(body[k], str) for k in ("type", "message", "traceback"))
        or not body["type"]
        or not isinstance(body["disposition"], (str, type(None)))
        or type(body["code"]) not in (str, int, type(None))
        or not isinstance(body["evidence"], (list, tuple))
    ):
        raise ProtocolError("invalid native failure")
