"""Shared test double for the MAGEMin subprocess slot context."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Callable, Iterator


class FakeMageminSubprocessSlot:
    """Match the production context and record each engine-start mark."""

    def __init__(self) -> None:
        self.acquisitions = 0
        self.active = 0
        self.engine_start_marks: list[float] = []
        self.events: list[str] = []

    @contextmanager
    def __call__(self) -> Iterator[Callable[[float], None]]:
        self.acquisitions += 1
        self.active += 1
        self.events.append('enter')
        try:
            yield self.mark_engine_started
        finally:
            self.active -= 1
            self.events.append('exit')

    def mark_engine_started(self, legitimate_envelope_s: float) -> None:
        if self.active <= 0:
            raise AssertionError('engine start marked without an acquired slot')
        self.engine_start_marks.append(float(legitimate_envelope_s))
