"""Who references a graph asset from outside the graph system: any field of any ScriptableObject, prefab or scene.

A project may hand graphs out through its own data (``BotData.fsm``), so a graph with no GraphOwner and no parent
graph is not necessarily dead. Unity keeps such a reference as ``{fileID: 11400000, guid: …, type: 2}`` in the YAML
of the referencing object (``m_AssetGUID`` for an Addressables reference), so a text scan finds them all.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List

from .container import ContainerError, ObjectRef, Slot, documents, value_of
from .project import CONTAINER_SUFFIXES, Cache
from .typedwalk import object_ref_usage

_GUID_RE = re.compile(rb"[Gg][Uu][Ii][Dd]: ([0-9a-f]{32})")
_FILE_ID_RE = re.compile(r"fileID: (-?\d+)")
# Object lists of graph containers: an entry there is a use only if the graph really uses it.
GRAPH_REF_LISTS = ("_objectReferences", "_boundGraphObjectReferences")
_CACHE_KEY = "\0graph guids"  # what the entries were computed for: another set of graphs means another scan


@dataclass
class AssetRef:
    path: str
    obj: str  # the referencing object: "Guard (BotBrain)", "(BotData)", "PrefabInstance"
    field: str  # dotted path of the field

    @property
    def label(self) -> str:
        return f"{self.path} {self.obj}.{self.field}" if self.obj else f"{self.path} {self.field}"


def yaml_path(lines: List[str], i: int, start: int) -> str:
    """Dotted field path of line ``i`` inside the document starting at ``start``, from Unity's YAML indentation
    (list items sit at the indentation of their key)."""

    def split(text: str):
        item = text.startswith("- ")
        body = text[2:] if item else text
        key = body.split(":", 1)[0].strip() if ":" in body and not body.startswith("{") else None
        return item, key

    text = lines[i].lstrip(" ")
    col = len(lines[i]) - len(text)
    in_item, key = split(text)
    parts = [key] if key else []
    for j in range(i - 1, start, -1):
        text = lines[j].lstrip(" ")
        ind = len(lines[j]) - len(text)
        if not text or ind == 0:
            continue
        item, key = split(text)
        if in_item:  # the key of this list is at the same indentation
            if ind <= col and not item and key:
                parts.append(key)
                col, in_item = ind, False
            continue
        if item and ind + 2 == col:  # a sibling on the list item's own line
            col, in_item = ind, True
        elif ind < col and key:
            parts.append(key)
            col, in_item = ind, item
    return ".".join(reversed(parts))


def _object_of(ws, lines: List[str], doc, go_names: Dict[str, str]) -> str:
    start, end, cls, _ = doc
    if cls == "1001":
        return "PrefabInstance"
    script = value_of(lines, start, end, "m_Script") or ""
    name = ""
    if "guid" in script:
        path = ws.ref_path(ObjectRef.parse(script))
        name = Path(path).stem if path else ""
    if not name:
        name = (value_of(lines, start, end, "m_EditorClassIdentifier") or "").split("::")[-1].split(".")[-1]
    m = _FILE_ID_RE.search(value_of(lines, start, end, "m_GameObject") or "")
    go = go_names.get(m.group(1), "") if m and m.group(1) != "0" else ""
    return f"{go} ({name})" if go and name else go or (f"({name})" if name else "")


def _used_assets(ws, slot: Slot) -> set:
    """Which object-list entries have uses not already shown as parent edges?"""
    graph = ws.try_load(slot)
    if graph is None:
        return set()
    nested = {ref.guid for n in graph.nodes if (ref := graph.subgraph_ref(n)) is not None}
    usage = object_ref_usage(ws, graph)
    used = usage.indices
    return {r.guid for i, r in enumerate(graph.refs) if r.guid not in nested and (usage.unsafe or i in used)}


def _scan_file(ws, text: str, guids: set, slots: Dict[tuple, Slot]) -> List[list]:
    lines = text.split("\n")
    docs = documents(lines)
    go_names = {fid: value_of(lines, s, e, "m_Name") or "" for s, e, cls, fid in docs if cls == "1"}
    out = []
    for doc in docs:
        start, end, _, anchor = doc
        used = {}
        for i in range(start, end):
            m = _GUID_RE.search(lines[i].encode("utf-8", "replace"))
            if m is None or m.group(1).decode() not in guids:
                continue
            guid = m.group(1).decode()
            # Addressables store only m_AssetGUID. An ordinary PPtr also identifies a specific object.
            file_id = _FILE_ID_RE.search(lines[i])
            if file_id and ws.ref_slot(ObjectRef(int(file_id.group(1)), guid)) is None:
                continue
            field = yaml_path(lines, i, start)
            key = field.split(".")[-1]
            if key in GRAPH_REF_LISTS:
                slot = slots.get((anchor or None, key))
                if slot is None:
                    continue
                if key not in used:
                    used[key] = _used_assets(ws, slot)
                if guid not in used[key]:
                    continue
            if field.endswith("objectReference"):  # a prefab override names its property on the line above
                prop = value_of(lines, max(start, i - 2), i, "propertyPath")
                field = prop or field
            out.append([guid, anchor, _object_of(ws, lines, doc, go_names), field])
    return out


def graph_refs(ws) -> Dict[str, List[AssetRef]]:
    """References by target path, excluding owner assignments and dedicated subgraph edges."""
    assets = {s.path: s.anchor for s in ws.slots if not s.bound}
    paths = {guid: path for guid, path in ws.project.guid_to_path.items() if path in assets}
    guids = set(paths)
    assignments = {
        (o.path, o.anchor, o.graph.guid) for o in [*ws.owners.owners, *ws.owners.instances] if o.graph is not None
    }
    slots: Dict[str, Dict[tuple, Slot]] = {}
    for slot in ws.slots:
        slots.setdefault(slot.path, {})[(slot.anchor, slot.refs_key)] = slot
    targets = sorted((guid, path, assets[path]) for guid, path in paths.items())
    digest = hashlib.sha256((repr(targets) + ws.schema.source_stamp).encode()).hexdigest()
    cache = Cache(ws.project.root, "graph-refs")
    if cache.data.get(_CACHE_KEY) != digest:
        cache.data = {_CACHE_KEY: digest}
        cache.dirty = True
    out: Dict[str, List[AssetRef]] = {}
    seen = []
    for f in ws.project.iter_files(CONTAINER_SUFFIXES):
        rel = ws.project.rel(f)
        seen.append(rel)
        try:
            st = f.stat()
            hits = cache.get(rel, st)
            if not isinstance(hits, list) or any(
                not isinstance(row, list) or len(row) != 4 or not all(isinstance(v, str) for v in row) for row in hits
            ):
                data = f.read_bytes()
                hits = []
                if any(m.group(1).decode() in guids for m in _GUID_RE.finditer(data)):
                    text = data.decode("utf-8", "replace").replace("\r\n", "\n")
                    hits = _scan_file(ws, text, guids, slots.get(rel, {}))
                cache.put(rel, st, hits)
        except (ContainerError, OSError, ValueError) as error:
            ws.record_problem(rel, error, "unreadable-file")
            continue
        for guid, anchor, obj, field in hits:
            if field == "_graph" and (rel, anchor, guid) in assignments:
                continue
            target = paths.get(guid)
            if target and target != rel:  # a graph naming itself is not a use
                out.setdefault(target, []).append(AssetRef(rel, obj, field))
    cache.prune(seen + [_CACHE_KEY])
    cache.save()
    return out


def refs_to(ws, path: str) -> List[AssetRef]:
    """References to the graph asset at ``path`` that `owners` shows nowhere else."""

    return ws.asset_refs.get(path, [])
