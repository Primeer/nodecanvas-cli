"""Locating, reading and writing serialized graphs inside Unity YAML files.

Two container kinds exist:

* graph assets (``.asset``) — the ``Graph`` ScriptableObject keeps ``_serializedGraph``,
  ``_objectReferences`` and ``_graphSource``;
* bound graphs — a ``GraphOwner`` component inside a ``.prefab`` / ``.unity`` keeps
  ``_boundGraphSerialization``, ``_boundGraphObjectReferences`` and ``_boundGraphSource``.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import fsjson
from .errors import NodeCanvasCliError
from .storage import Change, commit
from .yamlscalar import encode, find_scalar

_DOC_RE = re.compile(r"^--- !u!(\d+) &(-?\d+)")
_REF_RE = re.compile(r"\{fileID: (-?\d+)(?:, guid: ([0-9a-f]{32}), type: (\d+))?\}")


GRAPH_FIELDS = (
    ("_serializedGraph", "_objectReferences", "_graphSource"),
    ("_boundGraphSerialization", "_boundGraphObjectReferences", "_boundGraphSource"),
)


class ContainerError(NodeCanvasCliError):
    pass


@dataclass
class ObjectRef:
    file_id: int
    guid: Optional[str] = None
    type: Optional[int] = None

    @classmethod
    def parse(cls, text: str) -> "ObjectRef":
        m = _REF_RE.search(text)
        if not m:
            raise ContainerError(f"cannot parse object reference: {text!r}")
        return cls(int(m.group(1)), m.group(2), int(m.group(3)) if m.group(3) else None)

    def dump(self) -> str:
        if self.guid:
            return f"{{fileID: {self.file_id}, guid: {self.guid}, type: {self.type}}}"
        return f"{{fileID: {self.file_id}}}"

    @property
    def is_null(self) -> bool:
        return self.file_id == 0 and not self.guid


def reference_index(index) -> Optional[int]:
    """FullSerializer indices can be integers or decimal strings, never booleans."""
    if isinstance(index, str) and index.isdecimal() and len(index) <= 10:
        return int(index)
    return index if type(index) is int else None


def reference_at(refs: List[ObjectRef], index) -> Optional[ObjectRef]:
    """Resolve a FullSerializer object index in its own reference table."""
    i = reference_index(index)
    return refs[i] if i is not None and 0 <= i < len(refs) else None


@dataclass
class Slot:
    """One serialized graph inside a file."""

    path: str  # project-relative
    graph_key: str
    refs_key: str
    source_key: str
    doc_start: int
    doc_end: int
    owner: Optional[str] = None  # GameObject name for bound graphs
    anchor: Optional[str] = None  # document fileID for bound graphs

    @classmethod
    def restore(cls, path: str, data) -> Optional[List[Slot]]:
        """Discard a whole cached document list if any of its entries is incomplete."""
        if not isinstance(data, list) or not data:
            return None
        try:
            slots = [cls(**row) for row in data]
        except TypeError:
            return None
        for slot in slots:
            if (
                slot.path != path
                or (slot.graph_key, slot.refs_key, slot.source_key) not in GRAPH_FIELDS
                or type(slot.doc_start) is not int
                or type(slot.doc_end) is not int
                or not 0 <= slot.doc_start < slot.doc_end
                or (slot.owner is not None and (not slot.bound or not isinstance(slot.owner, str)))
                or (slot.anchor is not None and not isinstance(slot.anchor, str))
            ):
                return None
        return slots if len({slot.address for slot in slots}) == len(slots) else None

    @property
    def bound(self) -> bool:
        return self.graph_key == "_boundGraphSerialization"

    @property
    def address(self) -> str:
        return f"{self.path}:{self.owner or self.anchor}" if self.bound else self.path

    @property
    def name(self) -> str:
        stem = Path(self.path).stem
        return f"{stem}:{self.owner or self.anchor}" if self.bound else stem


@dataclass
class LoadedGraph:
    slot: Slot
    data: dict
    refs: List[ObjectRef]
    version: Optional[float]
    file: Optional["UnityFile"] = field(repr=False, default=None)
    generation: int = field(repr=False, default=0)


def documents(lines: List[str]) -> List[Tuple[int, int, str, str]]:
    starts = [(i, m.group(1), m.group(2)) for i, line in enumerate(lines) if (m := _DOC_RE.match(line))]
    if not starts:
        return [(0, len(lines), "", "")]
    docs = []
    for n, (i, cls, fid) in enumerate(starts):
        end = starts[n + 1][0] if n + 1 < len(starts) else len(lines)
        docs.append((i, end, cls, fid))
    return docs


def value_of(lines: List[str], start: int, end: int, key: str) -> Optional[str]:
    for i in range(start, end):
        s = lines[i].lstrip(" ")
        if s.startswith(key + ":"):
            raw = s[len(key) + 1 :].strip()
            if key == "m_Name" and raw.startswith(("'", '"')):
                try:
                    span = find_scalar(lines, key, i, end)
                except ValueError as error:
                    raise ContainerError(str(error)) from error
                return span.value if span else raw
            return raw
    return None


class UnityFile:
    def __init__(self, abspath: Path, relpath: str, data: Optional[bytes] = None):
        self.abspath = abspath
        self.relpath = relpath
        raw = abspath.read_bytes() if data is None else data
        self.original = raw
        self._generations: Dict[str, int] = {}
        self.newline = "\r\n" if b"\r\n" in raw[:4096] else "\n"
        text = raw.decode("utf-8")
        self.lines = text.split(self.newline)
        self.dirty = False
        self._documents: Optional[List[Slot]] = None

    def slots(self) -> List[Slot]:
        if self._documents is not None:
            return self._documents
        out: List[Slot] = []
        docs = documents(self.lines)
        go_names = {}
        for s, e, cls, fid in docs:
            if cls == "1":
                name = value_of(self.lines, s, e, "m_Name")
                if name is not None:
                    go_names[fid] = name
        for s, e, cls, fid in docs:
            for gk, rk, sk in GRAPH_FIELDS:
                # Decode the scalar only on load. One broken document must not mask its neighbours.
                value = value_of(self.lines, s, e, gk)
                if not value or value in ("''", '""'):
                    continue
                owner = None
                if gk.startswith("_bound"):
                    go = value_of(self.lines, s, e, "m_GameObject")
                    if go:
                        m = re.search(r"fileID: (-?\d+)", go)
                        owner = go_names.get(m.group(1)) if m else None
                out.append(Slot(self.relpath, gk, rk, sk, s, e, owner, fid or None))
        names = Counter(x.owner for x in out if x.owner)
        for x in out:
            if x.owner and names[x.owner] > 1:
                x.owner = f"{x.owner}#{x.anchor}"
        if len({x.address for x in out}) != len(out):
            raise ContainerError(f"{self.relpath}: several graphs share the same address")
        self._documents = out
        return out

    def find_slot(self, slot: Slot) -> Slot:
        for current in self.slots():
            if (
                current.address == slot.address
                and current.anchor == slot.anchor
                and current.graph_key == slot.graph_key
            ):
                return current
        raise ContainerError(f"{slot.address}: the graph changed on disk; reload before editing")

    def generation(self, slot: Slot) -> int:
        return self._generations.get(slot.address, 0)

    def accept(self, draft: UnityFile, content: bytes, saved: List[LoadedGraph]) -> None:
        self.original = content
        self.lines = draft.lines
        self._documents = draft.slots()
        for graph in saved:
            graph.generation += 1
            self._generations[graph.slot.address] = graph.generation
            graph.slot = self.find_slot(graph.slot)
        self.dirty = False

    def graph_json(self, slot: Slot) -> str:
        try:
            span = find_scalar(self.lines, slot.graph_key, slot.doc_start, slot.doc_end)
        except ValueError as e:
            raise ContainerError(f"{slot.address}: {e}") from e
        if span is None:
            raise ContainerError(f"{slot.address}: {slot.graph_key} not found")
        return span.value

    def load(self, slot: Slot) -> LoadedGraph:
        if not slot.bound:
            external = value_of(self.lines, slot.doc_start, slot.doc_end, "_externalSerializationFile")
            if external and not ObjectRef.parse(external).is_null:
                raise ContainerError(f"{slot.address}: external serialization is unsupported")
        try:
            data = fsjson.loads(self.graph_json(slot))
        except (ValueError, RecursionError) as e:
            raise ContainerError(f"{slot.address}: graph JSON is invalid: {e}") from e
        refs = [ObjectRef.parse(t) for t in self._refs_lines(slot)[1]]
        version = None
        vi = self._find_key(slot.source_key, slot.doc_start, slot.doc_end)
        if vi is not None:
            v = value_of(self.lines, vi + 1, min(vi + 8, slot.doc_end), "_version")
            try:
                version = float(v) if v else None
                if version is not None and not math.isfinite(version):
                    raise ValueError
            except ValueError as e:
                raise ContainerError(f"{slot.address}: invalid serialization version {v!r}") from e
        return LoadedGraph(slot, data, refs, version, self, self.generation(slot))

    def _find_key(self, key: str, start: int, end: int) -> Optional[int]:
        for i in range(start, end):
            s = self.lines[i].lstrip(" ")
            if s.startswith(key + ":"):
                return i
        return None

    def _refs_lines(self, slot: Slot) -> Tuple[Tuple[int, int, int], List[str]]:
        i = self._find_key(slot.refs_key, slot.doc_start, slot.doc_end)
        if i is None:
            raise ContainerError(f"{slot.address}: {slot.refs_key} not found")
        line = self.lines[i]
        indent = len(line) - len(line.lstrip(" "))
        rest = line.strip()[len(slot.refs_key) + 1 :].strip()
        if rest == "[]":
            return (i, i + 1, indent), []
        if rest:
            raise ContainerError(f"{slot.address}: unsupported format for {slot.refs_key}")
        items = []
        list_indent = None
        j = i + 1
        while j < slot.doc_end:
            s = self.lines[j]
            st = s.lstrip(" ")
            level = len(s) - len(st)
            if st.startswith("- ") and level >= indent:
                if list_indent is None:
                    list_indent = level
                if list_indent != level or not _REF_RE.fullmatch(st[2:].strip()):
                    raise ContainerError(f"{slot.address}: unsupported item in {slot.refs_key}")
                items.append(st[2:])
                j += 1
            elif st and level > indent:
                raise ContainerError(f"{slot.address}: unsupported indentation in {slot.refs_key}")
            else:
                break
        return (i, j, indent), items

    def store(self, graph: LoadedGraph) -> None:
        slot = graph.slot
        (ri, rj, rindent), previous_refs = self._refs_lines(slot)
        if graph.refs:
            new_refs = [" " * rindent + slot.refs_key + ":"] + [" " * rindent + "- " + r.dump() for r in graph.refs]
        else:
            new_refs = [" " * rindent + slot.refs_key + ": []"]
        span = find_scalar(self.lines, slot.graph_key, slot.doc_start, slot.doc_end)
        if span is None:
            raise ContainerError(f"{slot.address}: {slot.graph_key} not found")
        try:
            text = fsjson.dumps(graph.data)
        except (TypeError, ValueError, RecursionError) as e:
            raise ContainerError(f"{slot.address}: cannot serialize graph: {e}") from e
        edits = []
        # Preserve quoting, escapes, folding, whitespace and list indentation on unchanged fields.
        if span.value != text and fsjson.dumps(fsjson.loads(span.value)) != text:
            edits.append((span.start_line, span.end_line, encode(slot.graph_key, span.key_indent, text)))
        if [ObjectRef.parse(v) for v in previous_refs] != graph.refs:
            edits.append((ri, rj, new_refs))
        if not edits:
            return
        edits.sort(reverse=True)
        delta = 0
        for a, b, repl in edits:
            self.lines[a:b] = repl
            delta += len(repl) - (b - a)
        slot.doc_end += delta
        self._documents = None
        self.dirty = True

    def to_bytes(self) -> bytes:
        return self.newline.join(self.lines).encode("utf-8")

    def save(self) -> None:
        if self.dirty:
            content = self.to_bytes()
            commit([Change(self.abspath, content, self.original)])
            self.original = content
            self.dirty = False
