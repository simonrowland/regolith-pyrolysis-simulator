"""Recording primitives shared with private engine interpreters."""
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from enum import Enum
import inspect
import json
import logging
import struct
from unittest.mock import patch
import warnings

CELL_METADATA = ("hostname", "wall_s", "cpu_s")


def exact(value):
    if isinstance(value, float):
        return {"f64": struct.pack(">d", value).hex()}
    if isinstance(value, bytes):
        return {"bytes": value.hex()}
    if isinstance(value, Enum):
        return exact(value.value)
    if is_dataclass(value):
        from simulator.diagnostic_helpers import binary_pot_battery as battery
        result = {f.name: exact(getattr(value, f.name)) for f in fields(value)
                  if not (isinstance(value, battery.EquilibrateCell)
                          and f.name in CELL_METADATA)}
        if hasattr(value, "vaporock_full_speciation_Pa"):
            result["vaporock_full_speciation_Pa"] = exact(value.vaporock_full_speciation_Pa)
        return result
    if isinstance(value, Mapping):
        return {"map": [[k, exact(v)] for k, v in value.items() if k != "producer_pid"]}
    if isinstance(value, tuple):
        return {"tuple": [exact(v) for v in value]}
    if isinstance(value, list):
        return [exact(v) for v in value]
    return value


def emit(log, **event):
    # Synchronous worker requests let parent and child share one ordered log.
    with log.open("a") as stream:
        print(json.dumps(event, allow_nan=False), file=stream)


def observe_warnings(stack, log, *, include_module=False):
    handler = logging.Handler(logging.WARNING)
    handler.emit = lambda record: emit(log, logger=record.name, level=record.levelname,
                                       message=record.getMessage())
    logging.getLogger().addHandler(handler)
    stack.callback(logging.getLogger().removeHandler, handler)
    stack.enter_context(warnings.catch_warnings())
    warnings.simplefilter("always")

    def warning(message, category, filename, lineno, file=None, line=None):
        event = dict(warning=category.__name__, message=str(message))
        if include_module:
            module = inspect.getmodule(None, filename)
            event["module"] = module.__name__ if module else filename.removesuffix(".py")
        emit(log, **event)

    stack.enter_context(patch.object(warnings, "showwarning", warning))
