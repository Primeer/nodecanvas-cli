"""Per-slot index for refs. Search keys do not depend on the C# schema or asset names."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional

from . import fsjson
from .container import ObjectRef, Slot
from .model import Graph, walk
from .project import Cache, file_stamp
from .schema import short_generic, simple_name
from .serialized import TARGET_VARIABLE_ID


@dataclass
class Entry:
    # Keep only searchable fields, grouped by owner in graph order.
    owners: list
    guids: List[str]
    uses_external: bool
    descriptions: Dict[str, str] = field(default_factory=dict)
    revision: list = field(default_factory=list)

    @classmethod
    def restore(cls, data) -> Optional[Entry]:
        """Treat incompatible or damaged rows as a cache miss."""
        if not isinstance(data, dict):
            return None
        try:
            entry = cls(**data)
        except TypeError:
            return None
        if not isinstance(entry.uses_external, bool):
            return None
        if not isinstance(entry.owners, list) or not isinstance(entry.descriptions, dict):
            return None
        if not isinstance(entry.guids, list) or any(not isinstance(g, str) for g in entry.guids):
            return None
        if any(not isinstance(v, str) for v in entry.descriptions.values()):
            return None
        for row in entry.owners:
            if not isinstance(row, list) or len(row) != 5:
                return None
            label, members, types, variables, ref = row
            if not isinstance(label, str) or (
                ref is not None
                and (
                    not isinstance(ref, list) or len(ref) != 2 or not isinstance(ref[0], str) or type(ref[1]) is not int
                )
            ):
                return None
            if not isinstance(members, list) or any(
                not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(x, str) for x in pair)
                for pair in members
            ):
                return None
            if any(
                not isinstance(values, list) or not all(isinstance(v, str) for v in values)
                for values in (types, variables)
            ):
                return None
        return entry

    @classmethod
    def build(cls, graph: Graph) -> Entry:
        rows = []
        uses_external = False
        for owner in graph.nodes + graph.connections:
            members, types, variables = [], [], []
            for _, obj in walk(owner):
                base = obj.get("_baseInfo")
                if isinstance(base, str) and "|" in base:
                    members.append(base.split("|", 2)[:2])
                if obj.get(fsjson.TYPE):
                    types.append(obj[fsjson.TYPE])
                if TARGET_VARIABLE_ID in obj or (
                    "_name" in obj and fsjson.TYPE not in obj and isinstance(obj["_name"], str) and "/" in obj["_name"]
                ):
                    var = graph.var_by_id(obj.get(TARGET_VARIABLE_ID))
                    uses_external |= var is None
                    name = var.get("_name") if var else obj.get("_name")
                    if name and name not in variables:
                        variables.append(name)
            sub = graph.subgraph_ref(owner)
            target = [sub.guid, sub.file_id] if sub and sub.guid else None
            rows.append([graph.owner_label(owner), members, types, variables, target])
        return cls(rows, [ref.guid for ref in graph.refs if ref.guid], uses_external)

    def matches(self, ws, query: str, kind: str) -> Iterable[tuple[str, str]]:
        q = query.strip().lower()
        declaring, _, member = q.rpartition(".")
        for label, members, types, variables, ref in self.owners:
            if kind in ("auto", "member"):
                for t, m in members:
                    if declaring and declaring not in (t.lower(), simple_name(t).lower()):
                        continue
                    name = m[4:] if m.startswith(("get_", "set_")) else m
                    if member in (name.lower(), m.lower()):
                        yield label, f"member {simple_name(t)}.{m}"
            if kind in ("auto", "type"):
                for t in types:
                    if q in (simple_name(t).lower(), short_generic(t).lower(), t.lower()):
                        yield label, f"type {short_generic(t)}"
            if kind in ("auto", "var"):
                for name in variables:
                    if name.lower() == q.lstrip("$"):
                        yield label, f"var ${name}"
                        break
            if ref and kind in ("auto", "graph"):
                slot = ws.ref_slot(ObjectRef(ref[1], ref[0]))
                if slot and matches_asset(slot.path, q):
                    yield label, "subgraph " + asset_name(slot.path)

    def refresh_descriptions(self, ws) -> bool:
        # Labels depend on defaults, overloads, names and variables of referenced assets.
        revision = [ws.schema.source_stamp]
        if self.uses_external:
            revision.append(ws.owners.binding_stamp)
        for guid in self.guids:
            path = ws.project.guid_to_path.get(guid)
            try:
                stamp = file_stamp(ws.project.abs(path).stat()) if path else None
            except OSError:
                stamp = None
            revision.append([path, stamp])
        if self.revision == revision:
            return False
        self.revision = revision
        self.descriptions.clear()
        return True


def asset_name(path: str) -> str:
    return path.rsplit("/", 1)[-1].removesuffix(".asset")


def matches_asset(path: str, query: str) -> bool:
    return query in (path.lower(), path.lower().rsplit("/", 1)[-1], asset_name(path).lower())


@dataclass
class Hit:
    slot: Slot
    label: str
    what: str
    detail: str


def search(ws, query: str, kind: str, *, describe: bool) -> Iterable[Hit]:
    """Parse changed graphs and lazily render just the matching nodes of a text query."""
    cache = Cache(ws.project.root, "references-v1")
    for slot in ws.slots:
        path = ws.project.abs(slot.path)
        try:
            st = path.stat()
        except OSError as error:
            ws.record_problem(slot.address, error)
            continue
        entry = Entry.restore(cache.get(slot.address, st))
        graph: Optional[Graph] = None
        dirty = False
        if entry is None:
            graph = ws.try_load(slot)
            if graph is None:
                continue
            entry = Entry.build(graph)
            dirty = True
        matches = list(entry.matches(ws, query, kind))
        if describe and matches:
            dirty = entry.refresh_descriptions(ws) or dirty
        for label, what in matches:
            detail = ""
            if describe and "->" not in label:
                if label not in entry.descriptions:
                    graph = graph or ws.try_load(slot)
                    if graph is None:
                        break
                    entry.descriptions[label] = ws.renderer(graph).node_label(graph.node(label))
                    dirty = True
                detail = entry.descriptions[label]
            yield Hit(slot, label, what, detail)
        if dirty:
            cache.put(slot.address, st, vars(entry))
    cache.prune(s.address for s in ws.slots)
    cache.save()
