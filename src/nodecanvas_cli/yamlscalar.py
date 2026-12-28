"""Minimal codec for the single YAML scalar Unity writes for a serialized graph.

Unity emits long strings as single-quoted flow scalars and folds them the way
libyaml does: when the column passes ``BEST_WIDTH`` a single space is replaced
by a line break plus indentation. Only that one field is touched; the rest of
the file is kept verbatim.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional

BEST_WIDTH = 80


@dataclass
class ScalarSpan:
    key: str
    key_indent: int
    start_line: int
    end_line: int  # exclusive
    value: str
    style: str  # "single", "double", "plain", "empty"


def _key_prefix(indent: int, key: str) -> str:
    return " " * indent + key + ":"


def find_scalar(lines: List[str], key: str, start: int = 0, stop: Optional[int] = None) -> Optional[ScalarSpan]:
    stop = len(lines) if stop is None else stop
    for i in range(start, stop):
        line = lines[i]
        stripped = line.lstrip(" ")
        if not stripped.startswith(key + ":"):
            continue
        indent = len(line) - len(stripped)
        rest = stripped[len(key) + 1 :]
        if rest and not rest.startswith(" "):
            continue
        rest = rest.lstrip(" ")
        if rest == "":
            return ScalarSpan(key, indent, i, i + 1, "", "empty")
        if rest.startswith("'"):
            return _read_single(lines, key, indent, i, rest, stop)
        if rest.startswith('"'):
            return _read_double(lines, key, indent, i, rest, stop)
        j = i + 1
        while j < stop and lines[j].startswith(" " * (indent + 1)) and not lines[j].lstrip(" ").startswith("- "):
            j += 1
        raw = [rest] + [line.strip() for line in lines[i + 1 : j]]
        return ScalarSpan(key, indent, i, j, _fold(raw), "plain")
    return None


def _read_single(lines: List[str], key: str, indent: int, i: int, rest: str, stop: int) -> ScalarSpan:
    body = rest[1:]
    raw = []
    j = i
    while True:
        text = body if j == i else lines[j].lstrip(" ")
        end = _closing_quote(text)
        if end is not None:
            tail = text[end + 1 :]
            if tail.strip() and not tail.startswith(" #"):
                raise ValueError(f"unexpected text after quoted scalar for {key!r}")
            raw.append(text[:end])
            break
        raw.append(text)
        j += 1
        if j >= stop:
            raise ValueError(f"unterminated single-quoted scalar for {key!r}")
    value = _fold(raw).replace("''", "'")
    return ScalarSpan(key, indent, i, j + 1, value, "single")


def _read_double(lines: List[str], key: str, indent: int, i: int, rest: str, stop: int) -> ScalarSpan:
    body = rest[1:]
    raw = []
    j = i
    while True:
        text = body if j == i else lines[j].lstrip(" ")
        end = _closing_double(text)
        if end is not None:
            tail = text[end + 1 :]
            if tail.strip() and not tail.startswith(" #"):
                raise ValueError(f"unexpected text after quoted scalar for {key!r}")
            raw.append(text[:end])
            break
        raw.append(text)
        j += 1
        if j >= stop:
            raise ValueError(f"unterminated double-quoted scalar for {key!r}")
    joined = ""
    for k, part in enumerate(raw):
        if k == 0:
            joined = part
        elif (len(joined) - len(joined.rstrip("\\"))) % 2:
            joined = joined[:-1] + part
        else:
            joined += ("\n" if part == "" else " " + part) if part or k < len(raw) - 1 else ""
    return ScalarSpan(key, indent, i, j + 1, _unescape(joined), "double")


def _closing_double(text: str) -> Optional[int]:
    k = 0
    while k < len(text):
        if text[k] == "\\":
            k += 2
            continue
        if text[k] == '"':
            return k
        k += 1
    return None


_DQ_ESC = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    '"': '"',
    "\\": "\\",
    "/": "/",
    "0": "\0",
    "b": "\b",
    "f": "\f",
    " ": " ",
    "a": "\a",
    "v": "\v",
    "e": "\x1b",
    "_": "\xa0",
    "N": "\x85",
    "L": "\u2028",
    "P": "\u2029",
    "\t": "\t",
}
_ESCAPE_WIDTH = {"x": 2, "u": 4, "U": 8}
_NEEDS_ESCAPE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ufffe\uffff]")


def _unescape(s: str) -> str:
    out, k = [], 0
    while k < len(s):
        if s[k] != "\\":
            out.append(s[k])
            k += 1
            continue
        if k + 1 == len(s):
            raise ValueError("incomplete YAML escape")
        code = s[k + 1]
        k += 2
        if code in _ESCAPE_WIDTH:
            width = _ESCAPE_WIDTH[code]
            digits = s[k : k + width]
            if len(digits) != width or not re.fullmatch(r"[a-fA-F0-9]+", digits):
                raise ValueError(f"invalid YAML escape \\{code}{digits}")
            out.append(chr(int(digits, 16)))
            k += width
        elif code in _DQ_ESC:
            out.append(_DQ_ESC[code])
        else:
            raise ValueError(f"unknown YAML escape \\{code}")
    result = "".join(out)
    if re.search(r"[\ud800-\udfff]", result):
        result = result.encode("utf-16-le", "surrogatepass").decode("utf-16-le")
    return result


def encode_double(key: str, key_indent: int, value: str) -> List[str]:
    """Single-line double-quoted scalar; exact for any string."""
    esc = []
    for ch in value:
        if ch == "\\":
            esc.append("\\\\")
        elif ch == '"':
            esc.append('\\"')
        elif ch == "\n":
            esc.append("\\n")
        elif ch == "\r":
            esc.append("\\r")
        elif ch == "\t":
            esc.append("\\t")
        elif _NEEDS_ESCAPE.match(ch):
            esc.append(("\\x%02x" if ord(ch) <= 255 else "\\u%04x") % ord(ch))
        else:
            esc.append(ch)
    return [_key_prefix(key_indent, key) + ' "' + "".join(esc) + '"']


def encode(key: str, key_indent: int, value: str) -> List[str]:
    """Unity-style single-quoted folding when it decodes back exactly, else a double-quoted line."""
    if _NEEDS_ESCAPE.search(value):
        return encode_double(key, key_indent, value)
    lines = encode_single(key, key_indent, value)
    span = find_scalar(lines, key)
    if span is not None and span.value == value and span.end_line == len(lines):
        return lines
    return encode_double(key, key_indent, value)


def _closing_quote(text: str) -> Optional[int]:
    k = 0
    while k < len(text):
        if text[k] == "'":
            if k + 1 < len(text) and text[k + 1] == "'":
                k += 2
                continue
            return k
        k += 1
    return None


def _fold(raw: List[str]) -> str:
    out = raw[0]
    pending_breaks = 0
    for part in raw[1:]:
        if part == "":
            pending_breaks += 1
            continue
        out += "\n" * pending_breaks if pending_breaks else " "
        pending_breaks = 0
        out += part
    return out + "\n" * pending_breaks if pending_breaks else out


def encode_single(key: str, key_indent: int, value: str) -> List[str]:
    """Emit ``key: 'value'`` folded like Unity/libyaml (``yaml_emitter_write_single_quoted``)."""
    indent = key_indent + 2
    lines: List[str] = []
    cur = _key_prefix(key_indent, key) + " '"
    column = len(cur)
    breaks = False
    n = len(value)
    k = 0
    while k < n:
        ch = value[k]
        if ch == " ":
            # libyaml breaks only at the first of several spaces: a line may not end in a space,
            # parsers drop trailing spaces when folding
            if column >= BEST_WIDTH and k != 0 and k != n - 1 and value[k + 1] != " " and value[k - 1] != " ":
                lines.append(cur)
                cur = " " * indent
                column = indent
            else:
                cur += ch
                column += 1
        elif ch == "\n":
            if not breaks:
                lines.append(cur)
                cur = ""
            lines.append(cur)
            cur = ""
            column = 0
            breaks = True
        else:
            if breaks:
                cur = " " * indent
                column = indent
            if ch == "'":
                cur += "''"
                column += 2
            else:
                cur += ch
                column += 1
            breaks = False
        k += 1
    if breaks:
        cur = " " * indent
    cur += "'"
    lines.append(cur)
    return lines
