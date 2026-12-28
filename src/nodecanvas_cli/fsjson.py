"""JSON reader/writer that round-trips FullSerializer output byte for byte.

Numbers keep their original text (C# formats floats differently from Python), key order is
preserved, and strings are escaped the way FullSerializer escapes them.
"""

from __future__ import annotations

import json
import math
from typing import Any

# FullSerializer's metadata is distinct from user-defined fields of the serialized class.
TYPE = "$type"
OBJECT_ID = "$id"
REFERENCE = "$ref"
CONTENT = "$content"
VERSION = "$version"
METADATA = frozenset({TYPE, OBJECT_ID, REFERENCE, VERSION})


def type_name(obj: dict, default: str = "") -> str:
    return obj.get(TYPE) or default


class Num(float):
    """A float that remembers how it was written."""

    __slots__ = ("text",)
    text: str

    def __new__(cls, text: str):
        obj = float.__new__(cls, text)
        obj.text = text
        return obj

    def __repr__(self) -> str:
        return self.text


def _unique_object(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def load_input(text: str) -> Any:
    """Read user-authored JSON. Only existing FullSerializer data may contain nonfinite numbers."""

    def number(token: str) -> float:
        value = float(token)
        if not math.isfinite(value):
            raise ValueError(f"non-finite number {token!r}")
        return value

    return json.loads(text, parse_float=number, parse_constant=number, object_pairs_hook=_unique_object)


def loads(text: str) -> Any:
    # FullSerializer writes float infinities and NaN as bare Infinity/-Infinity/NaN
    return json.loads(text, parse_float=Num, parse_constant=Num, object_pairs_hook=_unique_object)


_ESC = {'"': '\\"', "\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t", "\b": "\\b", "\f": "\\f"}


def _str(s: str) -> str:
    out = []
    for ch in s:
        e = _ESC.get(ch)
        if e is not None:
            out.append(e)
        elif ord(ch) < 0x20:
            out.append("\\u%04x" % ord(ch))
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _num(v) -> str:
    if isinstance(v, Num):
        return v.text
    if isinstance(v, int):
        return str(v)
    if v != v or v in (float("inf"), float("-inf")):
        raise ValueError("NaN/Infinity cannot be serialized")
    if float(v).is_integer() and abs(v) < 1e15:
        return f"{v:.1f}"
    r = repr(float(v))
    if "e" in r:
        mant, exp = r.split("e")
        sign = "-" if exp.startswith("-") else ""
        r = f"{mant}E{sign}{exp.lstrip('+-').rjust(2, '0')}"
    return r


def dumps(v: Any) -> str:
    parts: list[str] = []
    _write(v, parts)
    return "".join(parts)


def _write(v: Any, out: list) -> None:
    if v is None:
        out.append("null")
    elif v is True:
        out.append("true")
    elif v is False:
        out.append("false")
    elif isinstance(v, str):
        out.append(_str(v))
    elif isinstance(v, (int, float)):
        out.append(_num(v))
    elif isinstance(v, dict):
        out.append("{")
        first = True
        for k, x in v.items():
            if not first:
                out.append(",")
            first = False
            out.append(_str(k))
            out.append(":")
            _write(x, out)
        out.append("}")
    elif isinstance(v, (list, tuple)):
        out.append("[")
        for i, x in enumerate(v):
            if i:
                out.append(",")
            _write(x, out)
        out.append("]")
    else:
        raise TypeError(f"cannot serialize {type(v).__name__}")
