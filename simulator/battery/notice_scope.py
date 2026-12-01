"""Typed scoping for CaSiO3 disclosures shared across battery consumers."""

from __future__ import annotations

from engines.alphamelts.domain import (
    MELTS_CASIO3_FUSION_NOTICE_ORIGIN,
    THERMOENGINE_COMMISSIONING_NOTICE_ORIGIN,
)
from simulator.battery.enums import NoticeKind


MELTS_CASIO3_HHR_NOTICE_ORIGIN = (
    "simulator.battery.score.d476_cao_activity_model_caveat"
)
_CASIO3_ACTIVITY_CAVEAT_ORIGINS = frozenset(
    {
        MELTS_CASIO3_FUSION_NOTICE_ORIGIN,
        MELTS_CASIO3_HHR_NOTICE_ORIGIN,
    }
)


def is_casio3_activity_caveat(kind: NoticeKind, origin: str | None) -> bool:
    return (
        kind in {
            NoticeKind.ENGINE_MODEL_CAVEAT,
            NoticeKind.OUT_OF_CERTIFIED_BAND,
        }
        and origin in _CASIO3_ACTIVITY_CAVEAT_ORIGINS
    )


def is_thermoengine_commissioning_notice(
    kind: NoticeKind,
    origin: str | None,
) -> bool:
    return (
        kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        and origin == THERMOENGINE_COMMISSIONING_NOTICE_ORIGIN
    )
