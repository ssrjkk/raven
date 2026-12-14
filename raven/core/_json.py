"""Compact UTF-8 JSON shared by persistence and audit hashing."""

from __future__ import annotations

import json as _stdlib_json
from typing import Any, NoReturn

from pydantic_core import to_json


def _invalid_constant(value: str) -> NoReturn:
    raise _stdlib_json.JSONDecodeError("Invalid JSON constant", value, 0)


def _ordered(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _ordered(value[key]) for key in sorted(value)}
    if isinstance(value, (list, tuple)):
        return [_ordered(item) for item in value]
    return value


class _Json:
    JSONDecodeError = _stdlib_json.JSONDecodeError

    @staticmethod
    def loads(s: str | bytes) -> Any:
        try:
            return _stdlib_json.loads(s, parse_constant=_invalid_constant)
        except UnicodeDecodeError as exc:
            raise _stdlib_json.JSONDecodeError("Invalid Unicode", "", 0) from exc

    @staticmethod
    def dumps(obj: Any, **kwargs: Any) -> str:
        if kwargs.keys() - {"sort_keys", "indent", "default", "ensure_ascii"}:
            return _stdlib_json.dumps(obj, **kwargs)
        if kwargs.get("sort_keys"):
            obj = _ordered(obj)
        try:
            return to_json(
                obj,
                indent=2 if kwargs.get("indent") else None,
                fallback=kwargs.get("default"),
                ensure_ascii=kwargs.get("ensure_ascii", False),
                inf_nan_mode="null",
            ).decode("utf-8")
        except ValueError as exc:
            raise TypeError(str(exc)) from exc


json = _Json()
