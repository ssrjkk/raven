from __future__ import annotations

import pytest

from raven.core._json import json


def test_audit_wire_bytes() -> None:
    payload = {"я": "мир", "a": [{"b": 1e-5, "a": 1e-9}], "z": 1e16}
    wire = '{"a":[{"a":1e-9,"b":0.00001}],"z":1e+16,"я":"мир"}'
    assert json.dumps(payload, sort_keys=True, default=str) == wire
    assert json.loads(wire.encode()) == payload


@pytest.mark.parametrize("bad", [b"\xff", b"NaN", b"Infinity", b"{"])
def test_invalid_json(bad: bytes) -> None:
    with pytest.raises(json.JSONDecodeError):
        json.loads(bad)
