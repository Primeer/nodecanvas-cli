"""In-memory view over a deserialized NodeCanvas graph."""

from __future__ import annotations

import sys
from typing import Dict, Iterable, List, Optional, Tuple

from . import fsjson
from .container import LoadedGraph, ObjectRef, reference_at
from .errors import NodeCanvasCliError
from .serialized import (
    ENDPOINTS,
    NESTED_KEYS,
    NODE_UID,
    SUBGRAPH_VARIABLE_ID,
    TARGET_NODE_UID,
    TARGET_VARIABLE_ID,
    VARIABLE_ID,
    VARIABLE_MAP,
    is_connection,
    is_parameter,
    reflection_field,
    remap_connections,
    set_endpoints,
    source_id,
    target_id,
)

BT = "NodeCanvas.BehaviourTrees.BehaviourTree"
FSM = "NodeCanvas.StateMachines.FSM"
DT = "NodeCanvas.DialogueTrees.DialogueTree"
KINDS = {BT: "bt", FSM: "fsm", DT: "dt"}


class GraphError(NodeCanvasCliError):
    pass


def blackboard_variables(bb: dict, address: str) -> Dict[str, dict]:
    """Validate the variable table shared by local, component and asset blackboards."""
    variables = bb.get("_variables", {}) if isinstance(bb, dict) else None
    if not isinstance(variables, dict):
        raise GraphError(f"{address}: invalid blackboard variables")
    for name, var in variables.items():
        if not isinstance(var, dict) or any(
            key in var and not isinstance(var[key], str) for key in ("_name", VARIABLE_ID, fsjson.TYPE, "_missingType")
        ):
            raise GraphError(f"{address}: invalid blackboard variable {name!r}")
    return variables


def walk(obj, path=()):
    """Yield ``(path, dict)`` for every dict nested in ``obj``."""
    stack = [(path, obj)]
    while stack:
        prefix, value = stack.pop()
        if isinstance(value, dict):
            yield prefix, value
            stack.extend(
                (prefix + (key,), value[key]) for key in reversed(value) if isinstance(value[key], (dict, list))
            )
        elif isinstance(value, list):
            stack.extend(
                (prefix + (i,), value[i]) for i in reversed(range(len(value))) if isinstance(value[i], (dict, list))
            )


def tree_depths(graph: Graph, root: dict) -> Dict[int, int]:
    """Longest distances from root in a DAG, ignoring back edges in damaged trees.

    Reverse DFS finish order puts parents before their shared children. Thus a chain of
    Merge diamonds costs one visit per edge, even when there are millions of paths.
    """
    finished = []
    seen = set()
    stack = [(root, False)]
    while stack:
        node, leaving = stack.pop()
        if leaving:
            finished.append(node)
        elif id(node) not in seen:
            seen.add(id(node))
            stack.append((node, True))
            stack.extend((child, False) for child in reversed(graph.children(node)))
    depth = {id(root): 0}
    done = set()
    for node in reversed(finished):
        done.add(id(node))
        for child in graph.children(node):
            if id(child) not in done:
                depth[id(child)] = max(depth.get(id(child), 0), depth[id(node)] + 1)
    return depth


def subtree(graph: Graph, root: dict) -> List[dict]:
    """Depth-first execution order, visiting shared nodes exactly once."""
    return _traverse(graph, [root])


def _traverse(graph: Graph, roots: Iterable[dict]) -> List[dict]:
    order = []
    seen = set()
    stack = list(roots)
    stack.reverse()
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        order.append(node)
        stack.extend(reversed(graph.children(node)))
    return order


class Graph:
    def __init__(self, loaded: LoadedGraph):
        self.loaded = loaded
        self.data = loaded.data
        self.validate()
        self._index()

    def validate(self, *, check_ids: bool = True) -> None:
        """Check the shapes relied on by every consumer, before indexing or editing."""

        def invalid(reason: str):
            raise GraphError(f"{self.loaded.slot.address}: {reason}")

        def fields(obj: dict, at: str, expected: type, *keys: str) -> None:
            for field in keys:
                if field in obj and obj[field] is not None and not isinstance(obj[field], expected):
                    invalid(f"{at}.{field} must be a {expected.__name__}")

        def objects(obj: dict, at: str, key: str) -> list:
            items = obj.get(key)
            if items is None:
                return []
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                invalid(f"{at}.{key} must be an array of objects")
            return items

        if not isinstance(self.data, dict) or not isinstance(self.data.get("nodes"), list):
            invalid("not a NodeCanvas graph")
        if not isinstance(self.type, str):
            invalid("expected a graph type name")
        self.data.setdefault("connections", [])
        if not isinstance(self.connections, list):
            invalid("connections must be an array")
        for i, node in enumerate(self.nodes):
            if not isinstance(node, dict):
                invalid(f"invalid node #{i}")
            at = f"node #{i}"
            if check_ids and fsjson.OBJECT_ID in node and node[fsjson.OBJECT_ID] != str(i):
                invalid(f"{at} has a conflicting $id {node[fsjson.OBJECT_ID]!r}; cannot resolve connections safely")
            fields(node, at, str, NODE_UID, "_name", "_comment", "_tag")
            fields(node, at, dict, "_action", "_condition", "_actionList", *NESTED_KEYS)
            objects(node, at, VARIABLE_MAP)
            if fsjson.type_name(node) == "NodeCanvas.BehaviourTrees.ProbabilitySelector":
                objects(node, at, "childWeights")
            if self.kind == "dt":
                fields(node, at, dict, "statement", "_sourceNodeUID")
                fields(node, at, str, "_actorName")
                for choice in objects(node, at, "availableChoices"):
                    fields(choice, at, dict, "statement", "condition")
            pos = node.get("_position")
            if pos is not None and (
                not isinstance(pos, dict)
                or any(
                    isinstance(pos.get(axis, 0), bool)
                    or not isinstance(pos.get(axis, 0), (float, int))
                    or not -sys.float_info.max <= pos.get(axis, 0) <= sys.float_info.max
                    for axis in ("x", "y")
                )
            ):
                invalid(f"invalid position of node #{i}")
        for i, conn in enumerate(self.connections):
            if not isinstance(conn, dict):
                invalid(f"invalid connection #{i}")
            fields(conn, f"connection #{i}", dict, "_condition")
            for field in ENDPOINTS:
                endpoint = conn.get(field)
                if not isinstance(endpoint, dict) or not isinstance(endpoint.get(fsjson.REFERENCE), str):
                    invalid(f"invalid {field} of connection #{i}")
        bb = self.data.get("localBlackboard")
        if bb is not None:
            blackboard_variables(bb, self.loaded.slot.address)
        if self.data.get("derivedData") is not None and not isinstance(self.data["derivedData"], dict):
            invalid("invalid derivedData")
        if self.kind == "dt":
            for actor in objects(self.data.get("derivedData") or {}, "derivedData", "actorParameters"):
                fields(actor, "actor", str, "_keyName", VARIABLE_ID)

        # Validate only the protocol fields consumed generically. Arbitrary C# task data stays opaque.
        for path, obj in walk(self.data):
            for key in (
                fsjson.TYPE,
                TARGET_VARIABLE_ID,
                SUBGRAPH_VARIABLE_ID,
                TARGET_NODE_UID,
                "_baseInfo",
                "_paramsInfo",
                "_genericArgumentsInfo",
                "_missingType",
            ):
                if (
                    key in obj
                    and (obj[key] is not None or key in (fsjson.TYPE, "_missingType"))
                    and not isinstance(obj[key], str)
                ):
                    invalid(f"{'.'.join(map(str, path + (key,)))} must be a string")
            if is_parameter(obj):
                fields(obj, ".".join(map(str, path)), str, "_type", "_name")
            descriptor = reflection_field(fsjson.type_name(obj))
            if descriptor is not None:
                at = ".".join(map(str, path))
                fields(obj, at, dict, descriptor, "checkValue", "returnValue", "saveAs", "setValue", "parameter")
                for param in objects(obj, at, "parameters"):
                    fields(param, at + ".parameters", str, "_type", "_name")
            if self.kind == "dt" and path and path[-1] == "statement":
                fields(obj, ".".join(map(str, path)), str, "_text", "_meta")

    # ---------------------------------------------------------------- structure

    def _index(self) -> None:
        """Node ids are list indices; FullSerializer writes ``$id`` (== index) only on referenced nodes."""
        self.by_id: Dict[str, dict] = {str(i): n for i, n in enumerate(self.nodes)}
        self._ids = {id(n): str(i) for i, n in enumerate(self.nodes)}
        self.out: Dict[str, List[dict]] = {nid: [] for nid in self.by_id}
        self.inc: Dict[str, List[dict]] = {nid: [] for nid in self.by_id}
        self._edge_positions: Dict[int, Tuple[int, int]] = {}
        for index, c in enumerate(self.connections):
            s = source_id(c)
            t = target_id(c)
            if s in self.out:
                self._edge_positions[id(c)] = index, len(self.out[s])
                self.out[s].append(c)
            if t in self.inc:
                self.inc[t].append(c)

    def nid(self, node: dict) -> str:
        return self._ids[id(node)]

    def contains(self, node: dict) -> bool:
        """Node identity, independent of equal serialized values or recent renumbering."""
        return id(node) in self._ids

    def connection_index(self, connection: dict) -> int:
        """Distinct edges can be byte-identical, e.g. two dialogue choices with the same destination."""
        return self._edge_positions[id(connection)][0]

    def child_index(self, connection: dict) -> int:
        """Index in the source node's ordered choices, transitions or children."""
        return self._edge_positions[id(connection)][1]

    @property
    def type(self) -> str:
        return self.data.get("type", "")

    @property
    def kind(self) -> str:
        return KINDS.get(self.type, "graph")

    @property
    def name(self) -> str:
        return self.loaded.slot.name

    @property
    def nodes(self) -> List[dict]:
        return self.data["nodes"]

    @property
    def actors(self) -> List[dict]:
        return (self.data.get("derivedData") or {}).get("actorParameters") or []

    @property
    def connections(self) -> List[dict]:
        return self.data["connections"]

    @property
    def prime(self) -> Optional[dict]:
        return self.nodes[0] if self.nodes else None

    def node(self, nid) -> dict:
        key = str(nid).lstrip("#")
        if key not in self.by_id:
            raise GraphError(f"{self.name}: no node #{key}")
        return self.by_id[key]

    def first_parent(self, node: dict) -> Optional[dict]:
        return next(iter(self.parents(node)), None)

    def children(self, node: dict) -> List[dict]:
        return [self.by_id[target_id(c)] for c in self.out.get(self.nid(node), []) if target_id(c) in self.by_id]

    def parents(self, node: dict) -> List[dict]:
        return [self.by_id[source_id(c)] for c in self.inc.get(self.nid(node), []) if source_id(c) in self.by_id]

    def connection(self, src: dict, dst: dict) -> Optional[dict]:
        for c in self.out.get(self.nid(src), []):
            if target_id(c) == self.nid(dst):
                return c
        return None

    def internal_connections(self, nodes: List[dict]) -> List[dict]:
        ids = {self.nid(node) for node in nodes}
        return [c for c in self.connections if source_id(c) in ids and target_id(c) in ids]

    def redirect_incoming(self, node: dict, replacement: dict) -> None:
        """Retain all incoming edge metadata and the parents' parallel child lists."""
        for conn in self.inc[self.nid(node)]:
            set_endpoints(conn, source_id(conn), self.nid(replacement))
        self._index()

    def reorder(self, nodes: List[dict]) -> None:
        """Change the node order by identity, preserving all remaining edges."""
        mapping = {self.nid(n): str(i) for i, n in enumerate(nodes) if id(n) in self._ids}
        if any(source_id(c) not in mapping or target_id(c) not in mapping for c in self.connections):
            raise GraphError("cannot remove a node with connections")
        remap_connections(self.connections, mapping)
        self.data["nodes"] = nodes
        self._index()

    def remove(self, node: dict, *, recursive: bool) -> List[Tuple[dict, int, int]]:
        """Delete in one pass, retaining descendants that still have other parents.

        Return detached child slots of surviving parents in reverse order, with the
        number of links left after each removal. Parallel edges count independently.
        """
        root = self.nid(node)
        removed = {root}
        pending = [root] if recursive else []
        incoming: Dict[str, int] = {}
        while pending:
            current = pending.pop()
            for edge in self.out[current]:
                target = target_id(edge)
                if target in removed:
                    continue
                incoming[target] = incoming.get(target, len(self.inc[target])) - 1
                if not incoming[target]:
                    removed.add(target)
                    pending.append(target)

        # Only the requested root can have an incoming edge from outside the set.
        detached = []
        remaining: Dict[str, int] = {}
        for edge in reversed(self.inc[root]):
            src = source_id(edge)
            if src not in removed:
                remaining[src] = remaining.get(src, len(self.out[src])) - 1
                detached.append((self.by_id[src], self.child_index(edge), remaining[src]))
        self.connections[:] = [
            c for c in self.connections if source_id(c) not in removed and target_id(c) not in removed
        ]
        self.reorder([n for nid, n in self.by_id.items() if nid not in removed])
        return detached

    def make_prime(self, node: dict) -> None:
        if node is not self.prime:
            self.reorder([node] + [n for n in self.nodes if n is not node])

    def reachable(self, extra_roots: Iterable[dict] = ()) -> List[str]:
        """Follow connections from the prime node and any independent entry points."""
        roots = [self.prime] if self.prime is not None else []
        roots.extend(extra_roots)
        return [self.nid(node) for node in _traverse(self, roots)]

    # ---------------------------------------------------------------- blackboard

    @property
    def blackboard(self) -> dict:
        bb = self.data.get("localBlackboard")
        if not isinstance(bb, dict):
            bb = {"_variables": {}, fsjson.TYPE: "NodeCanvas.Framework.Internal.BlackboardSource"}
            self.data["localBlackboard"] = bb
        if not isinstance(bb.get("_variables"), dict):
            bb["_variables"] = {}
        return bb

    @property
    def variables(self) -> Dict[str, dict]:
        bb = self.data.get("localBlackboard")
        if isinstance(bb, dict) and isinstance(bb.get("_variables"), dict):
            return bb["_variables"]
        return {}

    def variable_issues(self) -> Iterable[str]:
        """Variable identity must be unambiguous when rebinding references across graphs."""
        seen: Dict[str, str] = {}
        for key, var in self.variables.items():
            if "VariableSeperator" in fsjson.type_name(var):
                continue
            missing = [k for k in ("_name", VARIABLE_ID, fsjson.TYPE) if not var.get(k)]
            if missing:
                yield f"${key} is missing {', '.join(missing)}"
                continue
            vid = var[VARIABLE_ID]
            if vid in seen:
                yield f"${key} and ${seen[vid]} share variable ID {vid}"
            seen[vid] = key

    def var_by_id(self, vid: Optional[str]) -> Optional[dict]:
        if not vid:
            return None
        for v in self.variables.values():
            if v.get("_id") == vid:
                return v
        return None

    def var_by_name(self, name: str) -> Optional[dict]:
        v = self.variables.get(name)
        if v is not None:
            return v
        for v in self.variables.values():
            if v.get("_name") == name:
                return v
        return None

    # ---------------------------------------------------------------- object references

    @property
    def refs(self) -> List[ObjectRef]:
        return self.loaded.refs

    def ref(self, index) -> Optional[ObjectRef]:
        return reference_at(self.refs, index)

    def subgraph_ref(self, node: dict, field: Optional[str] = None) -> Optional[ObjectRef]:
        """Resolve the nested graph in the reference table of the containing graph."""
        for key in (field,) if field else NESTED_KEYS:
            param = node.get(key)
            if isinstance(param, dict) and "_value" in param:
                return self.ref(param["_value"])
        return None

    def ref_index(self, ref: ObjectRef) -> int:
        for i, r in enumerate(self.refs):
            if r.guid == ref.guid and r.file_id == ref.file_id:
                return i
        if not self.refs:
            self.refs.append(ObjectRef(0))
            if ref.is_null:
                return 0
        self.refs.append(ref)
        return len(self.refs) - 1

    # ---------------------------------------------------------------- normalization

    def invalid_links(self) -> Iterable[Tuple[str, str]]:
        for c in self.connections:
            for key in ENDPOINTS:
                ref = c[key][fsjson.REFERENCE]
                if ref not in self.by_id:
                    yield key, ref

    def require_valid_links(self) -> None:
        for key, ref in self.invalid_links():
            raise GraphError(f"{self.name}: {key} points to missing node #{ref}")

    def renumber(self) -> Dict[str, str]:
        """Reorder nodes and connections the way ``Graph.UpdateNodeIDs`` + serialization do.

        Returns the old→new id map.
        """
        self.require_valid_links()
        order: List[str] = []
        visited = set()

        def assign(nid: str) -> None:
            stack = [nid]
            while stack:
                current = stack.pop()
                if current in visited:
                    continue
                visited.add(current)
                order.append(current)
                stack.extend(target_id(c) for c in reversed(self.out[current]))

        if self.prime is not None:
            assign("0")
        rest = [str(i) for i in range(len(self.nodes))]
        for nid in sorted(rest, key=lambda x: 0 if not self.inc.get(x) else 1):
            assign(nid)
        mapping = {old: str(i) for i, old in enumerate(order)}
        new_nodes = [self.by_id[old] for old in order]
        new_conns = []
        for old in order:
            new_conns.extend(self.out.get(old, []))
        remap_connections(new_conns, mapping)
        self.data["nodes"] = new_nodes
        self.data["connections"] = new_conns
        self._index()
        self.sync_ids()
        return mapping

    def sync_ids(self) -> None:
        """Write ``$id`` exactly on nodes referenced by a connection, as the last key."""
        referenced = set()
        for c in self.connections:
            referenced.add(source_id(c))
            referenced.add(target_id(c))
        for i, n in enumerate(self.nodes):
            n.pop(fsjson.OBJECT_ID, None)
            if str(i) in referenced:
                n[fsjson.OBJECT_ID] = str(i)

    def reindex(self) -> None:
        self._index()

    def iter_tasks(self) -> Iterable[Tuple[dict, tuple, dict]]:
        """Yield ``(owner, path, task)`` for every typed object inside nodes and connections."""
        for owner in list(self.nodes) + list(self.connections):
            for path, d in walk(owner):
                if path and fsjson.TYPE in d:
                    yield owner, path, d

    def owner_label(self, owner: dict) -> str:
        if is_connection(owner):
            return f"#{source_id(owner)}->#{target_id(owner)}"
        return f"#{self._ids.get(id(owner), '?')}"
