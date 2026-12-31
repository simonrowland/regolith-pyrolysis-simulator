"""One synchronous POSIX child per runner. Deadlines are absolute monotonic times.

Popen itself can block in the operating system during exec on a stalled mount.
Call serve() before engine imports. Earlier stdout noise causes a protocol error.
A reply completed at the deadline may be accepted or time out due to scheduling.
"""

import atexit
import math
import os
import select
import selectors
import signal
import subprocess
import threading
import time

from .messages import MAX_LINE_BYTES, ProtocolError, decode_line, encode_line, ready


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


def serve(bootstrap, *, max_line_bytes=MAX_LINE_BYTES):
    """Run in the child. bootstrap imports the engine and returns (READY, handler)."""
    _check_limit(max_line_bytes)
    with os.fdopen(os.dup(1), "wb") as replies, os.fdopen(os.dup(0), "rb") as requests:
        os.dup2(2, 1)
        with open(os.devnull, "rb") as empty:
            os.dup2(empty.fileno(), 0)
        identity, handler = bootstrap()
        replies.write(encode_line(identity, max_line_bytes))
        replies.flush()
        while line := requests.readline(max_line_bytes + 1):
            message = decode_line(line, max_line_bytes)
            if "request" not in message:
                raise ProtocolError("expected request")
            response = {"id": message["id"], "reply": handler(message["request"])}
            replies.write(encode_line(response, max_line_bytes))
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
        max_line_bytes=MAX_LINE_BYTES,
    ):
        until = _deadline(startup_timeout_s, deadline)
        expected = ready(engine_version, datafile_fingerprint)
        _check_limit(max_line_bytes)
        self._limit = max_line_bytes
        self._call_timeout = call_timeout_s
        self._busy = threading.Lock()
        self._state = threading.Lock()
        self._closed = False
        self._group_ok = None
        self._number = 0
        self._stderr = bytearray()
        self._drain = threading.Thread(target=self._drain_stderr, daemon=True)
        if time.monotonic() >= until:
            raise TimeoutError("startup deadline expired")
        self._process = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=0, start_new_session=True,
        )
        try:
            _live.add(self)
            self._drain.start()
            for stream in (self._process.stdin, self._process.stdout):
                os.set_blocking(stream.fileno(), False)
            if self._transfer(until) != expected:
                raise ProtocolError("wrong engine identity")
        except BaseException:
            self.close()
            raise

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
                    raise TimeoutError("runner deadline expired")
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
                                raise EOFError("incomplete runner reply")
                    except BlockingIOError:
                        continue
                if time.monotonic() >= until:
                    raise TimeoutError("runner deadline expired")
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
            until = _deadline(self._call_timeout, deadline)
            self._number += 1
            line = encode_line({"id": self._number, "request": request}, self._limit)
            self._transfer(until, line)
            response = self._transfer(until)
            if response.get("id") != self._number or "reply" not in response:
                raise ProtocolError("unexpected runner reply")
            return response["reply"]
        except BaseException:
            self.close()
            raise
        finally:
            self._busy.release()

    def close(self) -> bool:
        """Discard this stream. An interrupted close can resume until cleanup finishes."""
        return self._close(time.monotonic() + 2.2)

    def _close(self, deadline, signal_only=False):
        def remaining():
            return max(0, deadline - time.monotonic())

        if not self._state.acquire(timeout=0 if signal_only else remaining()):
            return False
        try:
            self._closed = True
            process = self._process
            process.stdin.close()
            if self._group_ok is None and process.returncode is None:
                if not signal_only:
                    # Wait briefly for EOF without releasing the leader PID.
                    pipe = select.poll()
                    pipe.register(process.stdout, select.POLLIN)
                    pipe.poll(min(200, int(remaining() * 1000)))
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass  # macOS returns EPERM for a zombie-only group.
                except OSError:
                    self._group_ok = False
                # Commit the signal outcome before any interruptible reap.
                if self._group_ok is None:
                    self._group_ok = True
            if signal_only:
                return
            process.wait(timeout=remaining())
            if self._drain.ident is not None:
                self._drain.join(timeout=remaining())
            process.stdout.close()
            process.stderr.close()
            _live.discard(self)
            return self._group_ok is not False and not self._drain.is_alive()
        except subprocess.TimeoutExpired:
            return False
        finally:
            self._state.release()
