"""One synchronous POSIX child per runner. Deadlines are absolute monotonic times.

Popen itself can block in the operating system during exec on a stalled mount.
Call serve() before engine imports. Earlier stdout noise causes a protocol error.
A reply completed at the deadline may be accepted or time out due to scheduling.
After a deadline, cleanup may take up to 2.2 seconds more before the error returns.
"""

import atexit
from contextlib import contextmanager
import errno
import json
import math
import os
import select
import selectors
import signal
import subprocess
import threading
import time

from .failures import (
    MissingProgram, NativeError, ProtocolError, RunnerDied, RunnerError,
    RunnerTimeout, StartupError, _native_failure,
)
from .messages import MAX_LINE_BYTES, decode_line, encode_line, ready


_live = set()


@atexit.register
def _close_all():
    deadline = time.monotonic() + 3
    runners = tuple(_live)
    for runner in runners:
        runner._close(deadline, signal_only=True)
    for runner in runners:
        runner._close(deadline)


def _check_limit(limit):
    if type(limit) is not int or limit < 8192:
        raise ValueError("runner line limit must be at least 8192 bytes")


def _failure_line(exc, limit, number=None):
    body = _native_failure(exc)
    frame = {"startup_failure": body} if number is None else {"id": number, "failure": body}
    try:
        return encode_line(frame, limit)
    except ProtocolError as error:
        # Invalid or oversized metadata must not turn a refusal into a death.
        for key in ("type", "message", "disposition"):
            text = body[key][:1000] if isinstance(body[key], str) else None
            # Escape surrogates and bound even worst-case JSON expansion.
            if text and (not text.isprintable() or len(json.dumps(text)) > 2400):
                text = ascii(text)[1:-1][:1000]
            body[key] = text
        body.update(code=None, evidence=[], traceback="", details={"metadata_dropped": ascii(str(error))[1:81]})
        return encode_line(frame, limit)


def serve(bootstrap, *, max_line_bytes=MAX_LINE_BYTES):
    """Run in the child. bootstrap imports the engine and returns (READY, handler)."""
    _check_limit(max_line_bytes)
    with os.fdopen(os.dup(1), "wb") as replies, os.fdopen(os.dup(0), "rb") as requests:
        os.dup2(2, 1)
        with open(os.devnull, "rb") as empty:
            os.dup2(empty.fileno(), 0)
        try:
            identity, handler = bootstrap()
        except Exception as exc:
            replies.write(_failure_line(exc, max_line_bytes))
            return
        replies.write(encode_line(identity, max_line_bytes))
        replies.flush()
        while line := requests.readline(max_line_bytes + 1):
            message = decode_line(line, max_line_bytes)
            if "request" not in message:
                raise ProtocolError("expected request")
            try:
                reply = handler(message["request"])
            except Exception as exc:
                line = _failure_line(exc, max_line_bytes, message["id"])
            else:
                line = encode_line({"id": message["id"], "reply": reply}, max_line_bytes)
            replies.write(line)
            replies.flush()


def _deadline(seconds, deadline):
    if not math.isfinite(seconds) or (deadline is not None and not math.isfinite(deadline)):
        raise ValueError("expected finite time limits")
    limit = time.monotonic() + seconds
    return limit if deadline is None else min(limit, deadline)


class Runner:
    """Launch argv once, checking the loaded identity before accepting calls."""

    def __init__(
        self, argv, *, engine_version, datafile_fingerprint,
        startup_timeout_s=30.0, call_timeout_s=60.0, deadline=None,
        max_line_bytes=MAX_LINE_BYTES, on_launch=None, stderr_fd=None, watchdog_grace_s=0.,
    ):
        until = _deadline(startup_timeout_s, deadline)
        expected = ready(engine_version, datafile_fingerprint)
        _check_limit(max_line_bytes)
        self._limit = max_line_bytes
        self._call_timeout = call_timeout_s
        self._watchdog_grace = watchdog_grace_s
        self._busy = threading.Lock()
        self._state = threading.Lock()
        self._closed = False
        self._number = 0
        self._stderr = bytearray()
        self._drain = threading.Thread(target=self._drain_stderr, daemon=True)
        self._process = None
        with self._guard("startup"):
            if time.monotonic() >= until:
                raise RunnerTimeout("startup deadline expired")
            try:
                self._process = subprocess.Popen(
                    argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE if stderr_fd is None else stderr_fd, bufsize=0,
                )
            except FileNotFoundError as exc:
                raise MissingProgram(str(exc)) from exc
            except (OSError, ValueError) as exc:
                if isinstance(exc, OSError) and exc.errno in (errno.EMFILE, errno.ENFILE):
                    raise
                raise StartupError(str(exc)) from exc
            _live.add(self)
            if self._process.stderr is not None:
                self._drain.start()
            for stream in (self._process.stdin, self._process.stdout):
                os.set_blocking(stream.fileno(), False)
            if on_launch is not None:
                on_launch(self)
            identity = self._transfer(until)
            if "startup_failure" in identity:
                cause = NativeError(identity["startup_failure"])
                raise StartupError(str(cause)) from cause
            if identity != expected:
                raise ProtocolError("wrong engine identity")

    @contextmanager
    def _guard(self, stage):
        try:
            yield
        except NativeError:
            raise
        except BaseException as exc:
            deadline = time.monotonic() + 2.2
            if stage == "call" and isinstance(exc, RunnerTimeout) and self._watchdog_grace:
                try:
                    self._process.send_signal(signal.SIGUSR1)
                    self._process.wait(timeout=min(self._watchdog_grace, 2.2))
                except (OSError, subprocess.TimeoutExpired):
                    pass
            # After a deadline signal first. A healthy idle child would leave on
            # closed stdin, and its clean exit would look like a death.
            cleaned = self._process is None or self._close(
                deadline, grace=not isinstance(exc, RunnerTimeout))
            code = self._process.returncode if self._process else None
            error = exc
            if isinstance(exc, (EOFError, BrokenPipeError)) or (
                isinstance(exc, RunnerTimeout) and code not in (None, -signal.SIGKILL)
            ):
                error = RunnerDied(str(exc))
            elif not isinstance(exc, RunnerError):
                raise
            error.stage = stage
            error.cleanup_ok = cleaned
            error.returncode = code
            error.signal = -code if code is not None and code < 0 else None
            error.stderr = self._stderr.decode("utf-8", errors="replace")
            if error is exc:
                raise
            raise error from exc

    def _drain_stderr(self):
        try:
            while chunk := self._process.stderr.read(8192):
                self._stderr.extend(chunk)
                del self._stderr[:-65536]
        except (OSError, ValueError):
            return

    def _transfer(self, until, line=None):
        if line is None:
            stream, event = self._process.stdout, selectors.EVENT_READ
            buf = bytearray()
        else:
            stream, event = self._process.stdin, selectors.EVENT_WRITE
            pending = memoryview(line)
        # Never hold the close lock while waiting. Recheck it before using a
        # descriptor that close() could have released to another runner.
        with selectors.DefaultSelector() as selector:
            with self._state:
                if self._closed:
                    raise EOFError("runner closed")
                selector.register(stream, event)
            while True:
                remaining = until - time.monotonic()
                if remaining <= 0:
                    raise RunnerTimeout("runner deadline expired")
                available = selector.select(min(remaining, 0.1))
                with self._state:
                    if self._closed:
                        raise EOFError("runner closed")
                    if not available:
                        continue
                    try:
                        if event == selectors.EVENT_WRITE:
                            n = os.write(stream.fileno(), pending)
                            pending = pending[n:]
                        else:
                            chunk = os.read(stream.fileno(), min(65536, self._limit - len(buf)))
                            if not chunk:
                                if buf:
                                    raise EOFError("incomplete runner reply")
                                raise EOFError
                    except BlockingIOError:
                        continue
                if time.monotonic() >= until:
                    raise RunnerTimeout("runner deadline expired")
                if line is None:
                    buf.extend(chunk)
                    if b"\n" in chunk:
                        return decode_line(bytes(buf), self._limit)
                    if len(buf) >= self._limit:
                        raise ProtocolError(f"line exceeds {self._limit} bytes")
                elif not pending:
                    return

    def call(self, request: dict, *, deadline=None) -> dict:
        """Exchange one message. Concurrent calls on the same runner are an error."""
        if not self._busy.acquire(blocking=False):
            raise RuntimeError("runner already busy")
        try:
            with self._guard("call"):
                until = _deadline(self._call_timeout, deadline)
                self._number += 1
                line = encode_line({"id": self._number, "request": request}, self._limit)
                self._transfer(until, line)
                response = self._transfer(until)
                if response.get("id") != self._number:
                    raise ProtocolError("wrong reply number")
                if "failure" in response:
                    raise NativeError(response["failure"])
                if "reply" not in response:
                    raise ProtocolError("expected reply")
                return response["reply"]
        finally:
            self._busy.release()

    @property
    def process(self):
        return self._process

    def is_alive(self):
        return self._process.poll() is None and not self._closed

    def close(self, *, deadline=None, signal_only=False) -> bool:
        """Discard this stream. Reap the child before propagating an interrupt."""
        until = _deadline(2.2, deadline)
        try:
            return self._close(until, signal_only=signal_only, grace=not self._closed)
        except (KeyboardInterrupt, SystemExit):
            self._close(until, grace=False)
            raise

    def _close(self, deadline, signal_only=False, grace=True):
        def remaining():
            return max(0, deadline - time.monotonic())

        # Before the lock: a call that holds it stops at its next poll.
        self._closed = True
        if not self._state.acquire(timeout=0 if signal_only else remaining()):
            return False
        try:
            process = self._process
            if process.returncode is None:
                if grace and not signal_only:
                    process.stdin.close()
                    pipe = select.poll()
                    pipe.register(process.stdout, select.POLLIN)
                    pipe.poll(min(200, int(remaining() * 1000)))
                process.kill()
            process.stdin.close()
            if signal_only:
                return False
            process.wait(timeout=remaining())
            if self._drain.ident is not None:
                self._drain.join(timeout=remaining())
            process.stdout.close()
            if process.stderr is not None:
                process.stderr.close()
            _live.discard(self)
            return not self._drain.is_alive()
        except (subprocess.TimeoutExpired, OSError):
            return False
        finally:
            self._state.release()
