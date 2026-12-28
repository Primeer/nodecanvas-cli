"""Project-level access: graph lookup by name, loading, subgraph resolution, saving."""

from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Dict, Iterable, List, NamedTuple, Optional

from .assetrefs import AssetRef, graph_refs
from .config import load as load_config
from .container import ContainerError, ObjectRef, Slot, UnityFile
from .model import Graph, GraphError
from .owners import External, Index, external_vars
from .project import Cache, Project, find_project_root
from .render import Renderer
from .schema import Schema
from .serialized import SUPPORTED_MAJOR, VARIABLE_ID
from .storage import Change, WriteConflict, commit
from .typedwalk import prune_refs
from .typenames import TypeNames


class SubgraphLink(NamedTuple):
    """A node of ``parent`` that runs the graph asset at ``path``."""

    parent: Graph
    node: dict
    path: str


class Workspace:
    def __init__(self, root: Optional[Path] = None):
        self.project = Project(find_project_root(root))
        self.schema = Schema(self.project)
        self.config = load_config(self.project.root)
        self.problems = self.project.problems
        self._files: Dict[str, UnityFile] = {}
        self._graphs: Dict[str, Graph] = {}
        self._slots: Optional[List[Slot]] = None
        self._types: Optional[TypeNames] = None
        self._links: Optional[List[SubgraphLink]] = None
        self._asset_slots: Optional[Dict[str, Slot]] = None
        self._owners_index: Optional[Index] = None
        self._asset_refs: Optional[Dict[str, List[AssetRef]]] = None

    @property
    def types(self) -> TypeNames:
        if self._types is None:
            self._types = TypeNames(self)
        return self._types

    def close(self) -> None:
        self.schema.close()

    # ------------------------------------------------------------------ discovery

    def file(self, rel: str) -> UnityFile:
        if rel not in self._files:
            self._files[rel] = UnityFile(self.project.abs(rel), rel)
        return self._files[rel]

    @property
    def slots(self) -> List[Slot]:
        if self._slots is None:
            cache = Cache(self.project.root, "slots-v1")
            out = []
            for rel in self.project.containers:
                try:
                    stat = self.project.abs(rel).stat()
                    slots = Slot.restore(rel, cache.get(rel, stat))
                    if slots is None:
                        slots = self.file(rel).slots()
                        cache.put(rel, stat, [vars(s) for s in slots])
                    out.extend(slots)
                except (OSError, UnicodeError, ContainerError) as e:
                    self.record_problem(rel, e)
            cache.prune(self.project.containers)
            cache.save()
            self._slots = out
        return self._slots

    def record_problem(self, address: str, error: Exception, code: str = "unreadable-graph") -> None:
        self.project.record_problem(address, error, code)

    def try_load(self, slot: Slot) -> Optional[Graph]:
        """Best effort for scans and indirect references. Direct queries use load() instead."""
        if slot.address not in self.problems:
            try:
                return self.load(slot)
            except (GraphError, ContainerError, OSError, UnicodeError) as e:
                self.record_problem(slot.address, e)
        return None

    def _kind_of(self, slot: Slot) -> Optional[str]:
        graph = self.try_load(slot)
        return graph.kind if graph else None

    def find(self, query: str, kind: Optional[str] = None) -> Slot:
        """Resolve a graph query; ``kind`` (bt/fsm/dt) narrows matches of equal precision."""
        q = query.strip()
        if not q:
            raise GraphError("graph name cannot be empty")
        p = self.project.resolve_path(q)
        if not p.is_file():
            p = self.project.root / q
        if p.is_file():
            rel = self.project.require_relative(p)
            pool = self.file(rel).slots()
            if not pool:
                raise GraphError(f"{rel}: no NodeCanvas graph in this file")
            cands = pool
        else:
            pool = self.slots
            low = q.lower()
            # A broken or wrong-kind exact match must never redirect a write to a less precise match.
            cands = (
                [s for s in pool if q in (s.address, s.name, s.path)]
                or [s for s in pool if low in (s.address.lower(), s.name.lower(), s.path.lower())]
                or [s for s in pool if s.name.lower().startswith((low + "_", low + " ", low + "-", low + "."))]
                or [s for s in pool if low in s.address.lower()]
            )
        if kind and cands:
            if len(cands) == 1:
                actual = self.load(cands[0]).kind
                if actual != kind:
                    raise GraphError(f"{cands[0].address}: expected a {kind} graph, found {actual}")
            else:
                cands = [s for s in cands if self._kind_of(s) == kind]
        if len(cands) == 1:
            return cands[0]
        if not cands:
            raise GraphError(f"no {kind + ' ' if kind else ''}graph matches {query!r} (try `nodecanvas-cli list`)")
        kinds = sorted({self._kind_of(s) or "?" for s in cands})
        hint = f"; narrow it with --kind {'/'.join(kinds)}" if kind is None and len(kinds) > 1 else ""
        raise GraphError(
            f"{query!r} is ambiguous: "
            + ", ".join(s.address for s in cands[:12])
            + (" …" if len(cands) > 12 else "")
            + hint
        )

    def load(self, slot: Slot) -> Graph:
        key = slot.address
        if key not in self._graphs:
            # Cached locations are hints. Always bind to the actual document read for editing.
            source = self.file(slot.path)
            current = source.find_slot(slot)
            loaded = source.load(current)
            if loaded.version is not None and int(loaded.version) != SUPPORTED_MAJOR:
                raise GraphError(
                    f"{slot.address}: NodeCanvas serialization version {loaded.version} is not supported (3.x only)"
                )
            self._graphs[key] = Graph(loaded)
        return self._graphs[key]

    def graph(self, query: str, kind: Optional[str] = None) -> Graph:
        return self.load(self.find(query, kind))

    def changed_paths(self) -> set:
        """Project-relative paths changed since HEAD or untracked."""
        paths: set[str] = set()
        for args in (
            ("diff", "--name-only", "--no-renames", "--relative", "-z", "HEAD"),
            ("ls-files", "--others", "--exclude-standard", "-z"),
        ):
            try:
                result = subprocess.run(["git", *args], cwd=self.project.root, capture_output=True, check=True)
            except (OSError, subprocess.CalledProcessError) as e:
                raise GraphError(f"--changed needs git: {e}") from e
            paths.update(
                Path(part).as_posix() for part in result.stdout.decode(errors="surrogateescape").split("\0") if part
            )
        return paths

    def changed_slots(self) -> List[Slot]:
        """Graph slots in files changed since HEAD or untracked (git), in slots order without repeats."""
        paths = self.changed_paths()
        return [s for s in self.slots if s.path in paths]

    def head_bytes(self, path: str) -> Optional[bytes]:
        """Read the baseline project-relative file, if it exists."""
        try:
            result = subprocess.run(
                ["git", "show", f"HEAD:./{path}"], cwd=self.project.root, capture_output=True, check=True
            )
        except (OSError, subprocess.CalledProcessError):
            return None
        return result.stdout

    def parents_of(self, slots: List[Slot]) -> List[Slot]:
        """Graphs directly running one of ``slots`` as a subgraph, without ``slots`` themselves. What a parent stores
        about a subgraph's variables is checked in the parent, so a changed subgraph concerns it as well."""
        paths = {s.path for s in slots}
        known = {s.address for s in slots}
        found = {link.parent.loaded.slot.address for link in self.subgraph_links() if link.path in paths}
        return [s for s in self.slots if s.address in found - known]

    def all_graphs(self, slots: Optional[Iterable[Slot]] = None) -> List[Graph]:
        selected = self.slots if slots is None else slots
        return [g for s in selected if (g := self.try_load(s)) is not None]

    # ------------------------------------------------------------------ references

    @property
    def owners(self) -> Index:
        if self._owners_index is None:
            self._owners_index = Index(self)
        return self._owners_index

    @property
    def asset_refs(self) -> Dict[str, List[AssetRef]]:
        if self._asset_refs is None:
            self._asset_refs = graph_refs(self)
        return self._asset_refs

    def subgraph_links(self) -> List[SubgraphLink]:
        """Every use of a graph asset as a subgraph, in graph and node order (computed once until a save)."""
        if self._links is None:
            links = []
            for g in self.all_graphs():
                for n in g.nodes:
                    ref = g.subgraph_ref(n)
                    slot = self.ref_slot(ref)
                    if slot is not None:
                        links.append(SubgraphLink(g, n, slot.path))
            self._links = links
        return self._links

    def ref_path(self, ref: ObjectRef) -> Optional[str]:
        if ref.guid:
            return self.project.guid_to_path.get(ref.guid)
        return None

    def ref_slot(self, ref: Optional[ObjectRef]) -> Optional[Slot]:
        """Resolve an asset by both GUID and local identifier, without deserializing it."""
        if ref is None or not ref.guid:
            return None
        path = self.ref_path(ref)
        if not path:
            return None
        if self._asset_slots is None:
            self._asset_slots = {s.path: s for s in self.slots if not s.bound}
        slot = self._asset_slots.get(path)
        return slot if slot and (slot.anchor is None or slot.anchor == str(ref.file_id)) else None

    def graph_reference_name(self, ref: ObjectRef) -> Optional[str]:
        """Shortest graph spec that resolves back to the same Unity object."""
        slot = self.ref_slot(ref)
        if slot is None:
            return None
        if not slot.name.startswith("$"):
            try:
                if self.find(slot.name).address == slot.address:
                    return slot.name
            except GraphError:
                pass  # Ambiguous short names need the project-relative path.
        return slot.path

    def ref_graph(self, ref: ObjectRef) -> Optional[Graph]:
        slot = self.ref_slot(ref)
        return self.try_load(slot) if slot else None

    def ref_display(self, ref: ObjectRef) -> str:
        path = self.ref_path(ref)
        if path:
            return Path(path).stem
        if ref.guid:
            return f"<missing {ref.guid[:8]}>"
        return f"<local {ref.file_id}>"

    def sub_vars(self, ref: ObjectRef) -> Dict[str, str]:
        g = self.ref_graph(ref)
        if g is None:
            return {}
        return {v[VARIABLE_ID]: v.get("_name", k) for k, v in g.variables.items() if v.get(VARIABLE_ID)}

    def renderer(self, graph: Graph, external: Optional[List[External]] = None) -> Renderer:
        def external_keys() -> set:
            entries = external if external is not None else external_vars(self, graph)
            return {e.key for e in entries if e.kind in ("global", "owner")}

        return Renderer(graph, self.schema, self.ref_display, self.sub_vars, external_keys)

    def register_new(self, f, graph: Graph, guid: str) -> None:
        """Make a not-yet-written asset resolvable (by name and GUID) for the rest of this run."""
        self._files[f.relpath] = f
        self.slots.append(graph.loaded.slot)
        self._graphs[graph.loaded.slot.address] = graph
        self.project.guid_to_path[guid] = f.relpath
        self._clear_indexes()

    def _clear_indexes(self) -> None:
        self._links = None
        self._asset_slots = None
        self._owners_index = None
        self._asset_refs = None

    # ------------------------------------------------------------------ saving

    def save(self, graph: Graph) -> None:
        self.save_many([graph])

    def save_many(
        self, graphs: Iterable[Graph], extra: Iterable[Change] = (), *, new_paths: Iterable[str] = ()
    ) -> None:
        """Serialize a batch before writing, combining all edits to each prefab/scene."""
        grouped: Dict[str, List[Graph]] = {}
        for graph in graphs:
            graph.validate()
            grouped.setdefault(graph.loaded.slot.path, []).append(graph)

        changes = list(extra)
        new = set(new_paths)
        staged = {}
        for path, group in grouped.items():
            source = group[0].loaded.file or self.file(path)
            self.project.require_relative(source.abspath)
            # Work on a private copy. A failed serialization or write leaves the source intact.
            draft = UnityFile(source.abspath, path, source.original)
            slots = {(s.graph_key, s.anchor): s for s in draft.slots()}
            edits = []
            for g in group:
                slot = g.loaded.slot
                current = slots.pop((slot.graph_key, slot.anchor), None)
                if current is None or g.loaded.file is not source or g.loaded.generation != source.generation(slot):
                    raise ContainerError(f"{slot.address}: duplicate, missing or stale graph")
                prune_refs(self, g)
                edits.append(replace(g.loaded, slot=current, file=draft))
            # Later documents may grow without moving the earlier ones.
            for edit in sorted(edits, key=lambda e: e.slot.doc_start, reverse=True):
                draft.store(edit)
            for graph in group:
                draft.find_slot(graph.loaded.slot)
            content = draft.to_bytes()
            changes.append(Change(source.abspath, content, None if path in new else source.original))
            staged[path] = (source, draft, content)

        try:
            commit(changes)
        except WriteConflict as e:
            raise ContainerError(str(e)) from e
        for path, (source, draft, content) in staged.items():
            source.accept(draft, content, [g.loaded for g in grouped[path]])
            self._files[path] = source
        self._graphs = {k: v for k, v in self._graphs.items() if v.loaded.slot.path not in grouped}
        self._slots = None
        self._clear_indexes()
        if new:
            self.project.invalidate()
