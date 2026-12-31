import math
import sys

import pytest

from openvapour.runner.messages import (
    ProtocolError, decode_line, encode_line, evidence_number, ready,
)


def test_exact_ordered_rows_and_raw_tags():
    values = [-0.0, math.ulp(0.0), sys.float_info.max, math.nan, math.inf, -math.inf]
    rows = [["β", evidence_number(x)] for x in values]
    message = {"id": 1, "reply": {"rows": rows, "table": "x" * 1_000_000}}
    line = encode_line(message)
    assert b"NaN" not in line and b"Infinity" not in line
    result = decode_line(line, len(line))
    assert result == message
    numbers = [value for _, value in result["reply"]["rows"]]
    assert [x.hex() for x in numbers[:3]] == [x.hex() for x in values[:3]]
    assert numbers[3:] == [{"nonfinite": s} for s in ("nan", "inf", "-inf")]
    with pytest.raises(ProtocolError):
        encode_line(message, len(line) - 1)
    with pytest.raises(ProtocolError):
        decode_line(line, len(line) - 1)


@pytest.mark.parametrize("token", [
    "NaN", "Infinity", "-Infinity", "1e400", "-1e400",
    '{"n":1,"n":2}', '{"nonfinite":"NaN"}', '{"nonfinite":"inf","n":0}',
])
def test_refuse_nested_token(token):
    with pytest.raises(ProtocolError):
        decode_line(b'{"id":1,"request":{"rows":[[0,' + token.encode() + b']]}}\n')


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, {1: 0}, 10**400])
def test_refuse_outgoing(value):
    with pytest.raises(ProtocolError):
        encode_line({"id": 1, "request": {"wt": [value]}})


@pytest.mark.parametrize("line", [
    b'{"id":1,"id":2,"reply":{}}\n', b'{"id":true,"reply":{}}\n',
    b'{"id":1.0,"reply":{}}\n', b'{"id":1,"reply":{},"request":{}}\n',
    b'{"id":1,"reply":{}}', b'{"id":1,"reply":{}}\n\n', b'[]\n',
    b'{"id":1,"reply":{"x":"\xff"}}\n', b'{"id":1,"reply":null}\n',
])
def test_refuse_bad_frame(line):
    with pytest.raises(ProtocolError):
        decode_line(line)


def test_ready_identity():
    identity = ready("demo", "abc")
    assert decode_line(encode_line(identity)) == {
        "protocol_version": 2, "engine_version": "demo", "datafile_fingerprint": "abc",
    }
    for invalid in (True, 2.0, 1):
        with pytest.raises(ProtocolError):
            encode_line(dict(identity, protocol_version=invalid))


def test_boolean_flags_are_distinct_from_numbers():
    message = {"id": 1, "request": {"full": False, "options": {"capture": True}}}
    flags = decode_line(encode_line(message))["request"]
    assert flags["full"] is False
    assert flags["options"]["capture"] is True
    with pytest.raises(ProtocolError):
        evidence_number(True)
