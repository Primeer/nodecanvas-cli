"""Graph owners and blackboards in prefabs, scenes and assets (``owners``, ``blackboards``).

* ``GraphOwner`` components (BehaviourTreeOwner, FSMOwner, DialogueTreeController and project
  subclasses) keep ``_graph`` (asset reference), ``_blackboard`` (a Blackboard component) and
  ``_serializedExposedParameters`` — per-owner overrides of the graph's exposed variables.
* ``Blackboard`` / ``GlobalBlackboard`` components and ``AssetBlackboard`` assets keep variables in
  ``_serializedBlackboard`` (and ``_serializedVariables``, which wins when present).

Component classes are recognised through the schema (anything deriving from NodeCanvas's
GraphOwner/Blackboard), not by fixed names.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import fsjson
from .container import ContainerError, ObjectRef, documents, value_of
from .model import Graph, GraphError, blackboard_variables, walk
from .schema import generic_args
from .serialized import TARGET_VARIABLE_ID, VALUE, VARIABLE_ID
from .yamlscalar import find_scalar

COMPONENT_MARKERS = ("_serializedExposedParameters:", "_serializedBlackboard:", "_serializedVariables:")
MARKERS = (
    *(marker.encode() for marker in COMPONENT_MARKERS),
    b"propertyPath: _graph",
    b"propertyPath: _serializedExposedParameters",
)
ROLE_CLASSES = {
    "GraphOwner": "owner",
    "GlobalBlackboard": "global",
    "Blackboard": "blackboard",
    "AssetBlackboard": "asset",
}
_FILE_ID_RE = re.compile(r"fileID: (-?\d+)")


@dataclass
class Exposed:
    var_id: str
    type: str  # ExposedParameter`1[[T, Asm]]
    data: dict
    refs: List[ObjectRef]

    @property
    def value_type(self) -> Optional[str]:
        args = generic_args(self.type)
        return args[0] if args else None


@dataclass
class Component:
    path: str
    anchor: str  # document fileID
    go: str  # GameObject name ("" for assets)
    role: str  # owner / blackboard / global / asset
    cls: str

    @property
    def address(self) -> str:
        return f"{self.path}:{self.go}" if self.go else self.path


@dataclass
class Owner(Component):
    graph: Optional[ObjectRef] = None
    blackboard: Optional[ObjectRef] = None
    bound: bool = False
    exposed: List[Exposed] = field(default_factory=list)


@dataclass
class BB(Component):
    identifier: str = ""
    variables: Dict[str, dict] = field(default_factory=dict)
    refs: List[ObjectRef] = field(default_factory=list)
    parent: Optional[ObjectRef] = None
    variable_refs: Dict[str, List[ObjectRef]] = field(default_factory=dict)

    def var(self, vid: Optional[str], name: Optional[str]) -> Optional[dict]:
        for v in self.variables.values():
            if vid and v.get(VARIABLE_ID) == vid:
                return v
        for k, v in self.variables.items():
            if name and (v.get("_name", k) == name):
                return v
        return None


@dataclass
class InstanceOverride:
    """A PrefabInstance overriding an owner's ``_graph`` or exposed parameters (not parsed further)."""

    path: str
    anchor: str
    source: Optional[ObjectRef]
    graph: Optional[ObjectRef]
    exposed: bool

    @property
    def address(self) -> str:
        return self.path


# ---------------------------------------------------------------------------- YAML helpers


def _ref_of(lines, s, e, key) -> Optional[ObjectRef]:
    v = value_of(lines, s, e, key)
    if not v or "fileID" not in v:
        return None
    r = ObjectRef.parse(v)
    return None if r.is_null else r


def _list_at(lines: List[str], i: int, end: int) -> Tuple[List[Tuple[int, str]], int]:
    """Items of the block list under the key on line ``i``: ``[(line, text after '- ')]``, next line."""
    line = lines[i]
    indent = len(line) - len(line.lstrip(" "))
    if line.rstrip().endswith("[]"):
        return [], i + 1
    items, j = [], i + 1
    item_indent = None
    while j < end:
        st = lines[j].lstrip(" ")
        ind = len(lines[j]) - len(st)
        if st and item_indent is None:
            if not st.startswith("- ") or ind < indent:
                break
            item_indent = ind
        if st.startswith("- ") and ind == item_indent:
            items.append((j, st[2:]))
        elif st and item_indent is not None and ind <= item_indent:
            break
        j += 1
    return items, j


def _key_line(lines, s, e, key) -> Optional[int]:
    for i in range(s, e):
        st = lines[i].lstrip(" ")
        if st.startswith(key + ":") or st.startswith("- " + key + ":"):
            return i
    return None


def _ref_list(lines, s, e, key) -> List[ObjectRef]:
    i = _key_line(lines, s, e, key)
    if i is None:
        return []
    items, _ = _list_at(lines, i, e)
    return [ObjectRef.parse(text) for _, text in items]


def _pairs(lines, s, e, key) -> List[Tuple[str, List[ObjectRef]]]:
    """``SerializationPair[]`` (``- _json: '...'`` + ``_references:``) as ``[(json, refs)]``."""
    i = _key_line(lines, s, e, key)
    if i is None:
        return []
    items, end = _list_at(lines, i, e)
    out = []
    starts = [ln for ln, _ in items] + [end]
    for n, ln in enumerate(starts[:-1]):
        stop = starts[n + 1]
        seg = lines[ln:stop]
        seg[0] = seg[0].replace("- ", "  ", 1)
        span = find_scalar(seg, "_json", 0, len(seg))
        text = span.value if span is not None else ""
        out.append((text, _ref_list(lines, ln + 1, stop, "_references")))
    return out


# ---------------------------------------------------------------------------- index


class Index:
    def __init__(self, ws):
        self.ws = ws
        self.owners: List[Owner] = []
        self.blackboards: List[BB] = []
        self.instances: List[InstanceOverride] = []
        self._files: Dict[str, List[str]] = {}
        self._go_names: Dict[str, Dict[str, str]] = {}
        self._owners_by_asset: Dict[str, List[Owner]] = {}
        self._instances_by_asset: Dict[str, List[InstanceOverride]] = {}
        self._scan()
        for owner in self.owners:
            slot = ws.ref_slot(owner.graph)
            if slot is not None:
                self._owners_by_asset.setdefault(slot.path, []).append(owner)
        for instance in self.instances:
            slot = ws.ref_slot(instance.graph)
            if slot is not None:
                self._instances_by_asset.setdefault(slot.path, []).append(instance)

    def _classify(self, script: Optional[ObjectRef], ident: Optional[str]) -> Optional[Tuple[str, str]]:
        schema = self.ws.schema
        decl = None
        path = self.ws.ref_path(script) if script is not None and script.guid else None
        if path and path.endswith(".cs"):
            decl = schema.find_simple(Path(path).stem)
        if decl is None and ident:
            name = ident.split("::")[-1].strip()
            decl = schema.find(name) or schema.find_simple(name.split(".")[-1])
        if decl is None:
            return None
        for c in schema.chain(decl):
            if c.name in ROLE_CLASSES and c.namespace == "NodeCanvas.Framework":
                return ROLE_CLASSES[c.name], decl.name
        return None

    def _candidates(self) -> List[str]:
        return self.ws.project.matching_containers("owner-files-v2", lambda data: any(m in data for m in MARKERS))

    def _scan(self) -> None:
        for rel in self._candidates():
            try:
                raw = self.ws.project.abs(rel).read_bytes()
                text = raw.decode("utf-8")
            except (OSError, UnicodeDecodeError) as error:
                self.ws.record_problem(rel + "#owners", error, "unreadable-owner")
                continue
            lines = text.split("\r\n" if b"\r\n" in raw[:4096] else "\n")
            self._files[rel] = lines
            self._scan_file(rel, lines)

    def _scan_file(self, rel: str, lines: List[str]) -> None:
        docs = documents(lines)
        go_names = self._go_names.setdefault(rel, {})
        for s, e, cls, fid in docs:
            if cls == "1":
                try:
                    go_names[fid] = value_of(lines, s, e, "m_Name") or ""
                except ContainerError as error:
                    self.ws.record_problem(f"{rel}#{fid}", error, "unreadable-owner")
        for s, e, cls, fid in docs:
            try:
                if cls == "1001":
                    self._scan_instance(rel, lines, s, e, fid)
                elif cls == "114":
                    self._scan_component(rel, lines, s, e, fid, go_names)
            except (ContainerError, GraphError, ValueError, RecursionError) as error:
                self.ws.record_problem(f"{rel}#{fid}", error, "unreadable-owner")

    def _scan_component(self, rel, lines, s, e, fid, go_names) -> None:
        body = "\n".join(lines[s:e])
        if not any(marker in body for marker in COMPONENT_MARKERS):
            return
        script = _ref_of(lines, s, e, "m_Script")
        ident = value_of(lines, s, e, "m_EditorClassIdentifier")
        kind = self._classify(script, ident)
        if kind is None:
            kind = self._structural(lines, s, e, ident)
        if kind is None:
            return
        role, cls_name = kind
        go_ref = value_of(lines, s, e, "m_GameObject") or ""
        m = _FILE_ID_RE.search(go_ref)
        go = go_names.get(m.group(1), "") if m and m.group(1) != "0" else ""
        if role == "owner":
            self.owners.append(self._owner(rel, lines, s, e, fid, go, cls_name))
        else:
            self.blackboards.append(self._blackboard(rel, lines, s, e, fid, go, role, cls_name))

    @staticmethod
    def _structural(lines, s, e, ident) -> Optional[Tuple[str, str]]:
        """Fallback when the component class is not in the sources: decide by serialized fields."""
        name = (ident or "").split("::")[-1].split(".")[-1] or "?"
        if (
            _key_line(lines, s, e, "_serializedExposedParameters") is not None
            and _key_line(lines, s, e, "_graph") is not None
        ):
            return "owner", name
        if _key_line(lines, s, e, "_serializedBlackboard") is None:
            return None
        if _key_line(lines, s, e, "_identifier") is not None:
            return "global", name
        go = value_of(lines, s, e, "m_GameObject") or ""
        return ("asset" if "fileID: 0}" in go else "blackboard"), name

    def _owner(self, rel, lines, s, e, fid, go, cls_name) -> Owner:
        bound = value_of(lines, s, e, "_boundGraphSerialization")
        exposed = []
        for text, refs in _pairs(lines, s, e, "_serializedExposedParameters"):
            data = fsjson.loads(text)
            if data is None:
                continue
            if not isinstance(data, dict) or not all(
                isinstance(data.get(key, ""), str) for key in (TARGET_VARIABLE_ID, fsjson.TYPE)
            ):
                raise ValueError("invalid exposed parameter")
            exposed.append(Exposed(data.get(TARGET_VARIABLE_ID, ""), fsjson.type_name(data), data, refs))
        return Owner(
            rel,
            fid,
            go,
            "owner",
            cls_name,
            graph=_ref_of(lines, s, e, "_graph"),
            blackboard=_ref_of(lines, s, e, "_blackboard"),
            bound=bool(bound and bound not in ("''", '""')),
            exposed=exposed,
        )

    def _blackboard(self, rel, lines, s, e, fid, go, role, cls_name) -> BB:
        variables: Dict[str, dict] = {}
        variable_refs: Dict[str, List[ObjectRef]] = {}
        pairs = _pairs(lines, s, e, "_serializedVariables")
        if pairs:
            refs: List[ObjectRef] = []
            for text, table in pairs:
                v = fsjson.loads(text)
                if not isinstance(v, dict) or not isinstance(v.get("_name"), str):
                    raise ValueError("invalid serialized blackboard variable")
                if v["_name"] in variables:
                    raise ValueError(f"duplicate blackboard variable {v['_name']!r}")
                variables[v["_name"]] = v
                variable_refs[v["_name"]] = table
            data = {"_variables": variables}
        else:
            refs = _ref_list(lines, s, e, "_objectReferences")
            span = find_scalar(lines, "_serializedBlackboard", s, e)
            data = fsjson.loads(span.value) if span is not None and span.value else {}
        variables = blackboard_variables(data, f"{rel}#{fid}")
        if role == "asset":
            identifier = value_of(lines, s, e, "m_Name") or Path(rel).stem
        elif role == "global":
            identifier = value_of(lines, s, e, "_identifier") or go
        else:
            identifier = go
        return BB(
            rel,
            fid,
            go,
            role,
            cls_name,
            identifier=identifier,
            variables=variables,
            refs=refs,
            variable_refs=variable_refs,
            parent=_ref_of(lines, s, e, "_parentBlackboard"),
        )

    def _scan_instance(self, rel, lines, s, e, fid) -> None:
        graph, exposed = None, False
        i = _key_line(lines, s, e, "m_Modifications")
        if i is None:
            return
        items, _ = _list_at(lines, i, e)
        for n, (ln, _) in enumerate(items):
            stop = items[n + 1][0] if n + 1 < len(items) else e
            prop = value_of(lines, ln, stop, "propertyPath") or ""
            if prop == "_graph":
                graph = _ref_of(lines, ln, stop, "objectReference")
            elif prop.startswith("_serializedExposedParameters"):
                exposed = True
        if graph is not None or exposed:
            self.instances.append(InstanceOverride(rel, fid, _ref_of(lines, s, e, "m_SourcePrefab"), graph, exposed))

    # ------------------------------------------------------------------ queries

    @cached_property
    def binding_stamp(self) -> str:
        """Revision of the facts that affect external variable labels in reference searches."""
        digest = hashlib.sha256()

        def address(ref):
            return (self.ws.ref_path(ref), ref.file_id) if ref else None

        for o in self.owners:
            digest.update(repr((o.path, o.anchor, address(o.graph), address(o.blackboard))).encode())
        for bb in self.blackboards:
            variables = [(name, v.get("_name"), v.get(VARIABLE_ID)) for name, v in bb.variables.items()]
            digest.update(repr((bb.path, bb.anchor, bb.role, bb.identifier, address(bb.parent), variables)).encode())
        return digest.hexdigest()

    def owners_of(self, g: Graph) -> List[Owner]:
        slot = g.loaded.slot
        if slot.bound:
            return [o for o in self.owners if o.path == slot.path and o.anchor == slot.anchor]
        return self._owners_by_asset.get(slot.path, [])

    def instances_of(self, g: Graph) -> List[InstanceOverride]:
        slot = g.loaded.slot
        return [] if slot.bound else self._instances_by_asset.get(slot.path, [])

    def bb_at(self, ref: Optional[ObjectRef], context_path: str) -> Optional[BB]:
        if ref is None:
            return None
        if ref.guid:
            path = self.ws.ref_path(ref)
            return next(
                (b for b in self.blackboards if b.path == path and b.anchor == str(ref.file_id)),
                None,
            )
        return next((b for b in self.blackboards if b.path == context_path and b.anchor == str(ref.file_id)), None)

    def owner_blackboards(self, o: Owner) -> List[BB]:
        """The owner's blackboard and its parent AssetBlackboard chain."""
        out: List[BB] = []
        bb = self.bb_at(o.blackboard, o.path)
        while bb is not None and all(bb is not x for x in out):
            out.append(bb)
            bb = self.bb_at(bb.parent, bb.path)
        return out

    def globals_named(self, identifier: str) -> List[BB]:
        return [b for b in self.blackboards if b.role == "global" and b.identifier == identifier]

    def local_name(self, path: str, file_id: int) -> str:
        """``GameObject (Component)`` for a local object reference inside ``path``."""
        lines = self._files.get(path)
        if lines is None:
            return f"<local {file_id}>"
        docs = documents(lines)
        go_names = self._go_names[path]
        for s, e, cls, fid in docs:
            if fid != str(file_id):
                continue
            if cls == "1":
                return go_names.get(fid, "?")
            go = _FILE_ID_RE.search(value_of(lines, s, e, "m_GameObject") or "")
            ident = (value_of(lines, s, e, "m_EditorClassIdentifier") or "").split("::")[-1].split(".")[-1]
            comp = ident or (lines[s + 1].rstrip(":") if s + 1 < len(lines) else "?")
            return f"{go_names.get(go.group(1), '?') if go else '?'} ({comp})"
        return f"<local {file_id}>"


# ---------------------------------------------------------------------------- variable resolution


@dataclass
class External:
    name: str
    vid: Optional[str]
    users: List[str]
    kind: str  # global / owner / missing-global / missing
    where: str = ""
    var: Optional[dict] = None
    key: Tuple[Optional[str], Optional[str]] = (None, None)


def external_vars(ws, g: Graph) -> List[External]:
    """Variables referenced by the graph but not on its local blackboard, with where they resolve."""
    refs: Dict[Tuple[Optional[str], Optional[str]], List[str]] = {}
    for owner in list(g.nodes) + list(g.connections):
        label = g.owner_label(owner)
        for _, d in walk(owner):
            if TARGET_VARIABLE_ID not in d and not (
                isinstance(d.get("_name"), str)
                and "/" in d["_name"]
                and set(d) <= {"_name", "_type", VALUE, fsjson.TYPE}
            ):
                continue
            vid, name = d.get(TARGET_VARIABLE_ID), d.get("_name")
            if (vid and g.var_by_id(vid) is not None) or (not vid and name and g.var_by_name(name) is not None):
                continue
            if vid and name and g.var_by_name(name) is not None:
                continue  # var-id-mismatch: a local variable of that name exists
            lst = refs.setdefault((vid, name), [])
            if label not in lst:
                lst.append(label)
    if not refs:
        return []
    idx = ws.owners
    out = []
    owners = idx.owners_of(g)
    for (vid, name), users in refs.items():
        display = name or (vid or "?")[:8]
        if name and "/" in name:
            ident, vname = name.split("/", 1)
            gbs = idx.globals_named(ident)
            hit = next(((b, b.var(None, vname)) for b in gbs if b.var(None, vname) is not None), None)
            if hit is not None:
                out.append(External(display, vid, users, "global", hit[0].address, hit[1], key=(vid, name)))
            elif gbs:
                out.append(
                    External(
                        display,
                        vid,
                        users,
                        "missing-global",
                        f'GlobalBlackboard "{ident}" ({gbs[0].address}) has no variable {vname}',
                        key=(vid, name),
                    )
                )
            else:
                out.append(
                    External(
                        display,
                        vid,
                        users,
                        "missing-global",
                        f'no GlobalBlackboard "{ident}" in the project',
                        key=(vid, name),
                    )
                )
            continue
        found = None
        for o in owners:
            for bb in idx.owner_blackboards(o):
                v = bb.var(vid, name)
                if v is not None:
                    found = (bb, v)
                    break
            if found:
                break
        if found is not None:
            bb, v = found
            out.append(External(display, vid, users, "owner", f"{bb.address} ({bb.cls})", v, key=(vid, name)))
        else:
            out.append(External(display, vid, users, "missing", key=(vid, name)))
    return out


def find_external_var(ws, g: Graph, name: str) -> Optional[dict]:
    """A variable named ``name`` outside the graph's blackboard: ``Ident/Var`` on a GlobalBlackboard, otherwise
    on an owner's blackboard (or its parent AssetBlackboard). Returned with ``_name`` as the graph writes it."""
    idx = ws.owners
    v = None
    if "/" in name:
        ident, vname = name.split("/", 1)
        v = next((b.var(None, vname) for b in idx.globals_named(ident) if b.var(None, vname) is not None), None)
    else:
        for o in idx.owners_of(g):
            v = next((bb.var(None, name) for bb in idx.owner_blackboards(o) if bb.var(None, name) is not None), None)
            if v is not None:
                break
    if v is None:
        return None
    out = dict(v)
    out["_name"] = name
    return out


def overridden_ids(ws, g: Graph) -> set:
    return {ex.var_id for o in ws.owners.owners_of(g) for ex in o.exposed}
