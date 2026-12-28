"""Walking a graph's serialized JSON together with the C# types of its fields.

The JSON alone does not tell an int from an index into ``_objectReferences``, nor what type a ``BBParameter`` of a
generic task expects. The walker follows the field declarations (substituting generic parameters along the
inheritance chain: ``SetVariable<T>``, ``class Foo : Bar<Pawn>``) and records

* object slots: ``(holder, key)`` of every int that indexes ``_objectReferences``;
* ``maybe``: ints in fields whose type it cannot tell, which may be such indices, so nothing may rely on them
  being free;
* bound parameters: parameters with a variable, with the type they expect.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

from . import fsjson
from .container import ObjectRef, reference_index
from .csharp import ClassDecl
from .model import Graph, walk
from .schema import bare_name, generic_args, generic_text_args, simple_name
from .serialized import (
    NESTED_KEYS,
    TARGET_VARIABLE_ID,
    VALUE,
    VARIABLE_MAP,
    bb_inner,
    element_type,
    is_parameter,
    is_unity_object,
)
from .typenames import ALIASES
from .typerel import UNITY_VALUE_TYPES

WRITE_FIELDS = {
    "saveAs",
    "returnValue",
    "current",
    "storeIndex",
    "boolVariable",
    "floatVariable",
    "intVariable",
    "saveIndexAs",
    "saveDistanceAs",
    "saveObjectAs",
    "savePositionAs",
    "saveTo",
}
_CLR_PRIMITIVES = set(ALIASES.values())
# Top-level graph fields that never hold object references.
_NO_REFS = {"type", "nodes", "connections", "canvasGroups", "localBlackboard", "translation", "zoomFactor", "comments"}


def is_write_field(key: Any, owner_type: str) -> bool:
    """Whether a parameter in this field stores into its variable rather than reads from it."""
    return key in WRITE_FIELDS or (key == "valueA" and simple_name(owner_type).startswith("Set"))


@dataclass
class BoundParam:
    """A parameter bound to a blackboard variable."""

    param: dict
    expected: Optional[str]  # the CLR type it works with; None when unknown
    field: Any  # the field (or list index) holding it
    path: Tuple  # from the walked root
    owner_type: str  # $type of the object declaring the field


class Usage(NamedTuple):
    slots: List[Tuple[Any, Any]]
    maybe: Set[int]
    unsafe: bool  # something could not be read at all: treat every index as used

    @property
    def indices(self) -> Set[int]:
        return {int(holder[key]) for holder, key in self.slots} | self.maybe


class _Walker:
    def __init__(self, ws):
        self.ws = ws
        self.schema = ws.schema
        self.slots: Dict[Tuple[int, Any], Tuple[Any, Any]] = {}
        self.maybe: Set[int] = set()
        self.params: List[BoundParam] = []
        self.unsafe = False
        self._envs: Dict[str, Dict[str, Dict[str, str]]] = {}

    # ------------------------------------------------------------------ types

    def _is_plain(self, t: Optional[str], ctx: Optional[ClassDecl]) -> bool:
        """Types whose ints are plain numbers: primitives and enums."""
        if not t:
            return False
        if t in ALIASES or t in _CLR_PRIMITIVES:
            return True
        decl = self.schema.find(t) if "." in t else None
        if decl is not None and decl.kind == "enum":
            return True
        return self.schema.enum_for(t, ctx) is not None

    def _generic_env(self, decl: ClassDecl, type_name: str) -> Dict[str, Dict[str, str]]:
        """``class full name -> {type parameter: CLR type}`` along the inheritance chain of a concrete type."""
        if type_name in self._envs:
            return self._envs[type_name]
        out: Dict[str, Dict[str, str]] = {}
        cur: Optional[ClassDecl] = decl
        values = generic_args(type_name)
        while cur is not None and cur.full_name not in out:
            env = dict(zip(cur.type_params, values))
            out[cur.full_name] = env
            base = next(
                (
                    (b, found)
                    for b in cur.bases
                    if (found := self.schema.resolve_base(cur, b)) is not None and found.kind != "interface"
                ),
                None,
            )
            if base is None:
                break
            values = [env.get(a) or self.ws.types.full(a, cur) for a in generic_text_args(base[0])]
            cur = base[1]
        self._envs[type_name] = out
        return out

    @staticmethod
    def _subst(text: Optional[str], env: Optional[Dict[str, str]]) -> Optional[str]:
        if not text or not env:
            return text
        if text in env:
            return env[text]
        return re.sub(r"\b\w+\b", lambda m: env.get(m.group(0), m.group(0)), text)

    def _expected(self, v: dict, t: Optional[str], ctx: Optional[ClassDecl]) -> Optional[str]:
        if v.get("_type"):
            return bare_name(v["_type"])
        boxed = generic_args(fsjson.type_name(v))
        inner = boxed[0] if boxed and "BBParameter" in fsjson.type_name(v) else bb_inner(t)
        if not inner:
            return None
        if "`" in inner or "." in inner.split("<")[0]:
            return bare_name(inner) if "`" in inner else self.ws.types.full(inner, ctx)
        if ctx is not None and set(re.findall(r"\b\w+\b", inner)) & set(ctx.type_params):
            return None  # an open generic parameter, nothing says what it stands for
        return self.ws.types.full(inner, ctx)

    # ------------------------------------------------------------------ walking

    def visit(
        self,
        v: Any,
        t: Optional[str],
        ctx: Optional[ClassDecl],
        holder: Any,
        key: Any,
        path: Tuple,
        owner_type: str,
    ) -> None:
        if v is None or isinstance(v, (bool, float)):
            return
        if isinstance(v, (int, str)):
            if reference_index(v) is not None and is_unity_object(self.schema, t, ctx):
                self.slots[(id(holder), key)] = (holder, key)
            elif isinstance(v, int) and not self._is_plain(t, ctx):
                self.maybe.add(v)
            return
        if isinstance(v, list):
            et = element_type(t)
            for i, x in enumerate(v):
                self.visit(x, et, ctx, v, i, path + (i,), owner_type)
            return
        if fsjson.CONTENT in v:
            self.visit(
                v[fsjson.CONTENT], v.get(fsjson.TYPE) or t, ctx, v, fsjson.CONTENT, path + (fsjson.CONTENT,), owner_type
            )
            return
        if is_parameter(v, t):
            expected = self._expected(v, t, ctx)
            if v.get(TARGET_VARIABLE_ID):
                self.params.append(BoundParam(v, expected, key, path, owner_type))
            if VALUE in v:
                self.visit(v[VALUE], expected, ctx, v, VALUE, path + (VALUE,), owner_type)
            return
        self._visit_object(v, t, ctx, path, owner_type)

    def _visit_object(self, v: dict, t: Optional[str], ctx: Optional[ClassDecl], path: Tuple, owner_type: str) -> None:
        dt = v.get(fsjson.TYPE) or t
        if dt and simple_name(dt) in UNITY_VALUE_TYPES:
            return
        decl = self.schema.find(dt) if dt else None
        if decl is None and dt:
            decl = self.schema.find_simple(simple_name(dt).split("<")[0], ctx)
        fields: Dict[str, Tuple[Any, ClassDecl]] = {}
        envs: Dict[str, Dict[str, str]] = {}
        if decl is not None:
            fields = {n: (f, c) for n, f, c in self.schema.ordered_fields(decl.full_name)}
            envs = self._generic_env(decl, v.get(fsjson.TYPE) or decl.full_name)
        own_type = v.get(fsjson.TYPE) or owner_type
        for k, x in v.items():
            if k in fsjson.METADATA:
                continue
            if k == "_recoveryState":
                self._recovery(x)
                continue
            if k in NESTED_KEYS and isinstance(x, dict) and reference_index(x.get(VALUE)) is not None:
                self.slots[(id(x), VALUE)] = (x, VALUE)
                continue
            f = fields.get(k)
            if f is not None:
                ftype = self._subst(re.sub(r"\s+", "", f[0].type), envs.get(f[1].full_name))
                self.visit(x, ftype, f[1], v, k, path + (k,), own_type)
            else:
                self.visit(x, None, ctx, v, k, path + (k,), own_type)

    def _recovery(self, text: Any) -> None:
        """A Missing wrapper keeps its original JSON as a string, with object indices of its own."""
        if not isinstance(text, str) or not text:
            return
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            self.unsafe = True
            return
        stack = [data]
        while stack:
            x = stack.pop()
            if isinstance(x, dict):
                stack.extend(x.values())
            elif isinstance(x, list):
                stack.extend(x)
            elif isinstance(x, int) and not isinstance(x, bool):
                self.maybe.add(x)

    def variable(self, var: dict) -> None:
        self._recovery(var.get("_recoveryState"))
        if VALUE in var:
            args = generic_args(fsjson.type_name(var))
            inner = bare_name(args[0]) if args else None
            self.visit(var[VALUE], inner, None, var, VALUE, (VALUE,), fsjson.type_name(var))


# ---------------------------------------------------------------------------- queries


def fragment_ref_usage(ws, obj: dict, *, variable: bool = False) -> Usage:
    """Find both known and possible object indices before moving a fragment to another graph."""
    w = _Walker(ws)
    if variable:
        w.variable(obj)
    else:
        w.visit(obj, None, None, None, None, (), fsjson.type_name(obj))
    return Usage(list(w.slots.values()), w.maybe, w.unsafe)


def node_ref_slots(ws, node: dict) -> List[Tuple[Any, Any]]:
    """Known reference slots in a node or connection."""
    return fragment_ref_usage(ws, node).slots


def variable_ref_slots(ws, var: dict) -> List[Tuple[Any, Any]]:
    """The same for the value of a blackboard variable."""
    return fragment_ref_usage(ws, var, variable=True).slots


def bound_params(ws, owner: dict) -> List[BoundParam]:
    """Parameters bound to a variable inside a node or connection, with the type each expects."""
    w = _Walker(ws)
    w.visit(owner, None, None, None, None, (), fsjson.type_name(owner))
    return w.params


def object_ref_usage(ws, g: Graph) -> Usage:
    w = _Walker(ws)
    for owner in list(g.nodes) + list(g.connections):
        w.visit(owner, None, None, None, None, (), fsjson.type_name(owner))
    for var in g.variables.values():
        w.variable(var)
    for k, v in g.data.items():
        if k not in _NO_REFS:
            w.visit(v, None, None, g.data, k, (k,), "")
    return Usage(list(w.slots.values()), w.maybe, w.unsafe)


def stale_refs(ws, g: Graph, usage: Optional[Usage] = None) -> List[int]:
    """Indices of ``_objectReferences`` entries nothing in the graph can be using."""
    usage = usage or object_ref_usage(ws, g)
    if usage.unsafe:
        return []
    used = usage.indices
    return [i for i, r in enumerate(g.refs) if not r.is_null and i not in used]


def prune_refs(ws, g: Graph) -> List[ObjectRef]:
    """Drop ``_objectReferences`` entries nothing uses, as NodeCanvas does when it saves; returns them.

    Indices are renumbered only when every use is known. With uses in fields of unknown types the dropped entries
    become nulls instead, so that no index can end up pointing at another object.
    """
    usage = object_ref_usage(ws, g)
    stale = stale_refs(ws, g, usage)
    if not stale:
        return []
    removed = [g.refs[i] for i in stale]
    for i in stale:
        g.refs[i] = ObjectRef(0)
    used = usage.indices
    if usage.maybe:
        while g.refs and g.refs[-1].is_null and len(g.refs) - 1 not in used:
            g.refs.pop()
        return removed
    # index 0 stays: FullSerializer omits a field holding 0, so it has to mean "no object"
    keep = [i for i in range(len(g.refs)) if i == 0 or i in used]
    remap = {old: new for new, old in enumerate(keep)}
    new_refs = [g.refs[i] for i in keep]
    for h, k in usage.slots:
        old = int(h[k])
        if old in remap and remap[old] != old:
            h[k] = str(remap[old]) if isinstance(h[k], str) else remap[old]
    g.refs[:] = [] if len(new_refs) == 1 and new_refs[0].is_null and 0 not in used else new_refs
    return removed


def used_variables(g: Graph, nodes: List[dict]) -> Dict[str, str]:
    """``variable id -> "r" | "w" | "rw"`` for variables referenced by ``nodes``."""
    out: Dict[str, str] = {}
    for n in nodes:
        for path, d in walk(n):
            vid = d.get(TARGET_VARIABLE_ID)
            if not vid or g.var_by_id(vid) is None:
                continue
            key = path[-1] if path else ""
            owner_type = _owner_type(n, path)
            if isinstance(key, int) and len(path) >= 2 and path[-2] == VARIABLE_MAP:
                # The parent writes into the subgraph on entry and reads back on exit.
                mode = ("r" if d.get("_canWrite") else "") + ("w" if d.get("_canRead") else "")
            else:
                mode = "w" if is_write_field(key, owner_type) else "r"
            out[vid] = "".join(sorted(set(out.get(vid, "") + (mode or "r"))))
    return out


def _owner_type(node: dict, path: Tuple) -> str:
    cur, t = node, fsjson.type_name(node)
    for p in path[:-1]:
        cur = cur[p]
        if isinstance(cur, dict) and fsjson.TYPE in cur:
            t = cur[fsjson.TYPE]
    return t
