"""Batch edits of a graph (``nodecanvas-cli apply``).

Operations address nodes by the ``#id`` shown by ``nodecanvas-cli show`` *before* the batch, or by an
alias given to a node created earlier in the same batch (``"id": "wait1"`` then ``"node": "wait1"``).
The batch is atomic: any failing operation aborts it and nothing is written.
"""

from __future__ import annotations

import copy
import difflib
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import fsjson
from .bindings import call_args, lost_bindings_by_identity
from .build import Builder, BuildError
from .errors import NodeCanvasCliError
from .layout import Layouter
from .lint import ERROR, introduced_issues, lint_graph, subgraph_issue
from .model import Graph, GraphError, walk
from .nodesize import Size, workspace_sizes
from .schema import bare_name, generic_args, simple_name, variable_value_type
from .serialized import (
    NESTED_KEYS,
    NODE_UID,
    STRUCTURAL_FIELDS,
    SUBGRAPH_FIELDS,
    SUBGRAPH_VARIABLE_ID,
    TARGET_VARIABLE_ID,
    VALUE,
    VARIABLE_ID,
    VARIABLE_MAP,
    connection_data,
    element_type,
    is_default,
    remap_connections,
    set_endpoints,
    set_position,
    subgraph_field,
)
from .typedwalk import prune_refs, used_variables, variable_ref_slots
from .typenames import ALIASES
from .views import render_graph, var_type

CHILD_LISTS = {  # lists kept parallel to a node's children, with the element added for a new child
    "NodeCanvas.BehaviourTrees.ProbabilitySelector": ("childWeights", lambda: {VALUE: 1.0}),
    "NodeCanvas.DialogueTrees.ProbabilitySelector": ("childOptions", lambda: {"weight": {VALUE: 1.0}}),
    "NodeCanvas.DialogueTrees.MultipleConditionNode": ("conditions", lambda: None),
    "NodeCanvas.DialogueTrees.MultipleChoiceNode": ("availableChoices", lambda: {"statement": {"_text": ""}}),
}
# Lists that may be longer than the children: entries past the last child are not linked yet
# (a MultipleChoiceNode's choices without a connection). Unlinking keeps the entry, as the first unlinked one.
UNLINKED_ENTRIES = {"NodeCanvas.DialogueTrees.MultipleChoiceNode"}
CONNECTION_TYPES = {
    "bt": "NodeCanvas.BehaviourTrees.BTConnection",
    "fsm": "NodeCanvas.StateMachines.FSMConnection",
    "dt": "NodeCanvas.DialogueTrees.DTConnection",
}


class OpError(NodeCanvasCliError):
    pass


class Editor:
    def __init__(self, ws, g: Graph, measured: Optional[Dict[int, Size]] = None):
        self.ws = ws
        self.g = g
        self.b = Builder(ws, g)
        self.handles: Dict[str, dict] = {str(i): n for i, n in enumerate(g.nodes)}
        self.lay = Layouter(g, ws.config.layout)
        self.measured = measured or {}  # sizes reported by the Unity Editor, by id(node)
        self.place_roots: List[dict] = []  # created or moved: need a slot under their parent
        self.check_roots: List[dict] = []  # kept in place: only checked for overlaps
        self.relayout_roots: List[dict] = []  # explicit "layout" op
        self.wrap_shifts: List[tuple] = []  # (wrapper, nodes that go below it): needs the wrapper's final size
        self.notes: List[str] = []
        self.before = {id(n): self.lay.pos(n) for n in g.nodes}
        self.op_moved: set = set()

    # ------------------------------------------------------------------ addressing

    def node(self, ref: Any) -> dict:
        key = str(ref).lstrip("#")
        if key not in self.handles:
            raise OpError(f"unknown node {ref!r}")
        n = self.handles[key]
        if not self.g.contains(n):
            raise OpError(f"node {ref!r} was removed earlier in this batch")
        return n

    def nid(self, node: dict) -> str:
        return self.g.nid(node)

    def conn(self, src: dict, dst: dict) -> dict:
        c = self.g.connection(src, dst)
        if c is None:
            raise OpError(f"no connection #{self.nid(src)} -> #{self.nid(dst)}")
        return c

    # ------------------------------------------------------------------ low level

    def _new_connection(self, src: dict, dst: dict, extra: Optional[dict] = None) -> dict:
        c = dict(extra or {})
        set_endpoints(c, self.nid(src), self.nid(dst))
        c[fsjson.TYPE] = CONNECTION_TYPES.get(self.g.kind, "NodeCanvas.Framework.Connection")
        return c

    def _insert_connection(self, c: dict, src: dict, index: Optional[int]) -> int:
        outs = self.g.out.get(self.nid(src), [])
        if index is None:
            index = len(outs)
        if type(index) is not int or not 0 <= index <= len(outs):
            raise OpError(f"connection index must be 0..{len(outs)}")
        if index < len(outs):
            pos = self.g.connection_index(outs[index])
        elif outs:
            pos = self.g.connection_index(outs[-1]) + 1
        else:
            pos = len(self.g.connections)
        self.g.connections.insert(pos, c)
        self.g.reindex()
        return index

    def _child_list_insert(self, parent: dict, index: int, item: Any = None, has_item: bool = False) -> None:
        spec = CHILD_LISTS.get(fsjson.type_name(parent).split("[")[0])
        if spec is None:
            return
        field, factory = spec
        if parent.get(field) is None:
            parent[field] = []
        lst = parent[field]
        if not isinstance(lst, list):
            raise OpError(f"{field} must be a list")
        linked = len(self.g.out.get(self.nid(parent), []))  # the new connection included
        if not has_item and self._keeps_unlinked(parent) and len(lst) >= linked:
            lst.insert(index, lst.pop(linked - 1))  # the connection takes the first unlinked entry
            return
        lst.insert(index, item if has_item else factory())

    def _child_list_remove(self, parent: dict, index: int, linked: int) -> Any:
        spec = CHILD_LISTS.get(fsjson.type_name(parent).split("[")[0])
        if spec is None:
            return None
        lst = parent.get(spec[0])
        if isinstance(lst, list) and index < len(lst):
            if self._keeps_unlinked(parent):
                lst.insert(linked, lst.pop(index))
                return None
            return lst.pop(index)
        return None

    @staticmethod
    def _keeps_unlinked(node: dict) -> bool:
        return fsjson.type_name(node).split("[")[0] in UNLINKED_ENTRIES

    def _link(
        self,
        src: dict,
        dst: dict,
        index: Optional[int] = None,
        extra: Optional[dict] = None,
        item: Any = None,
        has_item: bool = False,
    ) -> int:
        if self._is_ancestor(dst, src):
            raise OpError(f"connecting #{self.nid(src)} -> #{self.nid(dst)} would create a cycle")
        c = self._new_connection(src, dst, extra)
        idx = self._insert_connection(c, src, index)
        self._child_list_insert(src, idx, item, has_item)
        return idx

    def _unlink(self, src: dict, dst: dict) -> tuple:
        c = self.conn(src, dst)
        idx = self.g.child_index(c)
        self.g.connections.pop(self.g.connection_index(c))
        self.g.reindex()
        item = self._child_list_remove(src, idx, len(self.g.out[self.nid(src)]))
        return c, idx, item

    def validate_structure(self) -> None:
        """Connection limits are checked once, on the final state of the batch."""
        problems = []
        schema = self.ws.schema
        for n in self.g.nodes:
            t = fsjson.type_name(n)
            nid = self.nid(n)
            outs, ins = len(self.g.out.get(nid, [])), len(self.g.inc.get(nid, []))
            max_in, max_out = schema.connection_limits(t)
            if max_out is not None and max_out >= 0 and outs > max_out:
                problems.append(f"#{nid} {simple_name(t)} accepts at most {max_out} child(ren), has {outs}")
            if max_in is not None and max_in >= 0 and ins > max_in:
                problems.append(f"#{nid} {simple_name(t)} accepts at most {max_in} parent(s), has {ins}")
        if problems:
            raise OpError("after the batch: " + "; ".join(problems) + " (ids are positions before renumbering)")

    def _is_ancestor(self, a: dict, b: dict) -> bool:
        """Is ``a`` an ancestor of (or equal to) ``b``?"""
        if self.g.kind != "bt":
            return False
        stack, seen = [b], set()
        while stack:
            n = stack.pop()
            if n is a:
                return True
            if id(n) in seen:
                continue
            seen.add(id(n))
            stack.extend(self.g.parents(n))
        return False

    def _add_node(self, node: dict, prime: bool = False) -> dict:
        if prime:
            self.g.reorder([node] + self.g.nodes)
        else:
            self.g.nodes.append(node)
            self.g.reindex()
        self.place_roots.append(node)
        return node

    def graft(
        self, copies: List[dict], conns: List[dict], parent: Optional[dict] = None, index: Optional[int] = None
    ) -> dict:
        """Append a self-contained fragment, then attach its root if requested."""
        base = len(self.g.nodes)
        remap_connections(conns, {str(i): str(base + i) for i in range(len(copies))})
        self.g.nodes.extend(copies)
        self.g.connections.extend(conns)
        self.g.reindex()
        if parent is not None:
            self._link(parent, copies[0], index)
        return copies[0]

    def _remove_node(self, node: dict, *, recursive: bool = False) -> None:
        for parent, index, linked in self.g.remove(node, recursive=recursive):
            self._child_list_remove(parent, index, linked)

    def replace_leaf(self, node: dict, replacement: dict) -> None:
        if self.g.children(node) or node is replacement:
            raise OpError(f"cannot replace #{self.nid(node)} with a subtree")
        prime = node is self.g.prime
        self.g.redirect_incoming(node, replacement)
        self._remove_node(node)
        if prime:
            self.g.make_prime(replacement)
        self.check_roots.append(replacement)

    # ------------------------------------------------------------------ operations

    def op_add(self, op: dict) -> None:
        node = self.b.node(op["node"])
        parent = self.node(op["parent"]) if op.get("parent") is not None else None
        if parent is None and self.g.kind == "bt" and self.g.nodes:
            raise OpError('add: "parent" is required in a non-empty Behaviour Tree')
        self._add_node(node, prime=not self.g.nodes)
        if parent is not None:
            self._link(parent, node, op.get("index"), item=op.get("item"), has_item="item" in op)
        if "id" in op:
            self.handles[op["id"]] = node

    def op_remove(self, op: dict) -> None:
        node = self.node(op["node"])
        kids = self.g.children(node)
        if kids and not op.get("recursive"):
            raise OpError(f'#{self.nid(node)} has children; pass "recursive": true or unwrap/move them first')
        if node is self.g.prime and len(self.g.nodes) > 1 and self.g.kind == "bt" and not op.get("recursive"):
            raise OpError("cannot remove the root of a non-empty tree")
        self._remove_node(node, recursive=op.get("recursive", False))

    def op_move(self, op: dict) -> None:
        node = self.node(op["node"])
        parent = self.node(op["parent"])
        if self._is_ancestor(node, parent):
            raise OpError(f"cannot move #{self.nid(node)} under its own descendant #{self.nid(parent)}")
        extra, item, has_item = None, None, False
        old_parents = self.g.parents(node)
        if len(old_parents) > 1 and op.get("from") is None:
            raise OpError('move: multiple parents, specify "from"')
        if old_parents or op.get("from") is not None:
            src = old_parents[0] if op.get("from") is None else self.node(op["from"])
            c, _, item = self._unlink(src, node)
            spec = CHILD_LISTS.get(fsjson.type_name(src))
            # a choice stays with its MultipleChoiceNode; other entries travel with the child
            has_item = (
                spec is not None and spec == CHILD_LISTS.get(fsjson.type_name(parent)) and not self._keeps_unlinked(src)
            )
            extra = connection_data(c)
        self._link(parent, node, op.get("index"), extra, item, has_item)
        self.place_roots.append(node)

    def op_wrap(self, op: dict) -> None:
        node = self.node(op["node"])
        wrapper = self.b.node(op["with"])
        is_prime = node is self.g.prime
        self._add_node(wrapper, prime=is_prime)
        old = self.lay.pos(node)
        if old is not None and self.g.kind == "bt":
            self.place_roots.pop()  # the wrapper just appended by _add_node
            self.lay.set(wrapper, self.lay.snap(old[0]), self.lay.snap(old[1]))
            self.wrap_shifts.append((wrapper, [m for m in self.lay.subtree(node) if self.lay.pos(m) is not None]))
            self.check_roots.append(wrapper)
        self.g.redirect_incoming(node, wrapper)
        self._link(wrapper, node, 0)
        if "id" in op:
            self.handles[op["id"]] = wrapper

    def op_unwrap(self, op: dict) -> None:
        node = self.node(op["node"])
        kids = self.g.children(node)
        if len(kids) != 1:
            raise OpError(f"unwrap needs exactly one child, #{self.nid(node)} has {len(kids)}")
        child = kids[0]
        old, cpos = self.lay.pos(node), self.lay.pos(child)
        if old is not None and cpos is not None and self.g.kind == "bt":
            self.lay.translate([child], old[0] - cpos[0], old[1] - cpos[1])
        self._unlink(node, child)
        self.replace_leaf(node, child)

    def op_replace(self, op: dict) -> None:
        node = self.node(op["node"])
        new = self.b.node(op["with"])
        keep = {k: node[k] for k in ("_position", "_name", "_tag", "_comment", NODE_UID) if k in node}
        node.clear()
        node.update(new)
        for k, v in keep.items():
            node.setdefault(k, v)

    def op_connect(self, op: dict) -> None:
        src, dst = self.node(op["from"]), self.node(op["to"])
        extra = {}
        if op.get("condition") is not None:
            extra["_condition"] = self.b.task(op["condition"], "condition")
        self._link(src, dst, op.get("index"), extra or None, op.get("item"), "item" in op)

    def op_disconnect(self, op: dict) -> None:
        self._unlink(self.node(op["from"]), self.node(op["to"]))

    def op_disable(self, op: dict) -> None:
        c = self.conn(self.node(op["from"]), self.node(op["to"]))
        if op.get("value", True):
            c["_isDisabled"] = True
        else:
            c.pop("_isDisabled", None)

    def op_set(self, op: dict) -> None:
        if "from" in op:
            owner = self.conn(self.node(op["from"]), self.node(op["to"]))
        else:
            owner = self.node(op["node"])
        path = _parse_path(op["path"])
        container, ftype, ctx = owner, None, None
        cur_type = owner.get(fsjson.TYPE)
        for pos, k in enumerate(path):
            if isinstance(k, int):
                ftype = element_type(ftype)
            else:
                ftype, ctx = self._field_type(cur_type, k)
            if pos == len(path) - 1:
                break
            if not isinstance(container, (dict, list)):
                raise OpError(f"set: {op['path']}: cannot descend into scalar value")
            nxt = container[k] if isinstance(container, list) else container.get(k)
            if nxt is None:
                raise OpError(f"set: {op['path']}: {k!r} does not exist")
            container = nxt
            cur_type = container.get(fsjson.TYPE) if isinstance(container, dict) and fsjson.TYPE in container else None
        last = path[-1]
        if not isinstance(container, (dict, list)) or isinstance(container, list) != isinstance(last, int):
            raise OpError(f"invalid target for {op['path']}")
        if op.get("raw"):
            value = op["value"]
        elif last in ("_action",) or (ftype and ftype.endswith("ActionTask")):
            value = self.b.task(op["value"], "action")
        elif last in ("_condition",) or (ftype and ftype.endswith("ConditionTask")):
            value = self.b.task(op["value"], "condition")
        elif ftype is None and cur_type is not None and last not in ("_name", "_tag", "_comment", "_position"):
            raise OpError(f'set: {simple_name(cur_type)} has no field {last!r} (use "raw": true to force)')
        elif last == "_position" and container is owner:
            v = self.b.vector(op["value"], "Vector2")
            set_position(owner, v.get("x", 0.0), v.get("y", 0.0))
            return
        else:
            value = self.b.value(op["value"], ftype, ctx, last)
        if isinstance(container, list):
            container[last] = value
        elif value is None and op.get("value") is None:
            container.pop(last, None)
        else:
            container[last] = value

    def op_unset(self, op: dict) -> None:
        owner = self.node(op["node"])
        path = _parse_path(op["path"])
        container = owner
        for k in path[:-1]:
            container = container[k]
        if isinstance(container, list):
            container.pop(path[-1])
        elif isinstance(container, dict):
            container.pop(path[-1], None)
        else:
            raise OpError(f"invalid target for {op['path']}")

    def _field_type(self, type_name: Optional[str], key) -> tuple:
        if type_name is None or isinstance(key, int):
            return None, None
        for name, f, owner in self.b.ordered_fields(type_name):
            if name == key:
                return f.type, owner
        return None, None

    def local_var(self, ref: str) -> dict:
        var = self.g.var_by_name(ref.removeprefix("$"))
        if var is None:
            raise OpError(f"{ref!r} is not on this graph's blackboard")
        return var

    def op_var_add(self, op: dict) -> None:
        name = op["name"]
        if self.g.var_by_name(name) is not None:
            raise OpError(f"variable ${name} already exists")
        var = self.b.new_variable(name, op["type"], op.get("value"), op.get("public", False))
        items = list(self.g.blackboard["_variables"].items())
        at = self._var_position(op, items)
        items.insert(len(items) if at is None else at, (name, var))
        self.g.blackboard["_variables"] = dict(items)

    def _var_position(self, op: dict, items: List[tuple]) -> Optional[int]:
        """Where ``after`` / ``before`` / ``index`` put a variable among ``items``; ``None`` when none is given."""
        given = [k for k in ("after", "before", "index") if k in op]
        if len(given) > 1:
            raise OpError(f"give one of after, before, index, not {' and '.join(given)}")
        if not given:
            return None
        if given[0] == "index":
            index = op["index"]
            if not isinstance(index, int) or not 0 <= index <= len(items):
                raise OpError(f"index must be 0..{len(items)}")
            return index
        name = str(op[given[0]]).lstrip("$")
        for i, (key, var) in enumerate(items):
            if name in (key, var.get("_name")):
                return i + 1 if given[0] == "after" else i
        raise OpError(f"no variable or section {name!r}; there are: " + ", ".join(k for k, _ in items))

    def op_var_move(self, op: dict) -> None:
        var = self.local_var(op["name"])
        items = list(self.g.blackboard["_variables"].items())
        entry = next(((k, v) for k, v in items if v is var), None)
        if entry is None:
            raise OpError(f"${op['name']} is not on this graph's blackboard")
        items.remove(entry)
        at = self._var_position(op, items)
        if at is None:
            raise OpError("var-move needs after, before or index")
        items.insert(at, entry)
        self.g.blackboard["_variables"] = dict(items)

    def op_var_rename(self, op: dict) -> None:
        var = self.local_var(op["name"])
        new = op["to"]
        if not isinstance(new, str) or not new.strip():
            raise OpError("expected a non-empty variable name")
        if self.g.var_by_name(new) is not None:
            raise OpError(f"variable ${new} already exists")
        vid = var[VARIABLE_ID]
        old_vars = self.g.blackboard["_variables"]
        self.g.blackboard["_variables"] = {(new if v is var else k): v for k, v in old_vars.items()}
        var["_name"] = new
        for _, d in walk(self.g.data):
            if d.get(TARGET_VARIABLE_ID) == vid and "_name" in d:
                d["_name"] = new

    def op_var_remove(self, op: dict) -> None:
        var = self.local_var(op["name"])
        vid = var[VARIABLE_ID]
        users = [g for g in self._var_users(vid)]
        if users and not op.get("force"):
            raise OpError(f'${var["_name"]} is used by {", ".join(users)}; pass "force": true to remove anyway')
        vars_ = self.g.blackboard["_variables"]
        for k in [k for k, v in vars_.items() if v is var]:
            del vars_[k]

    def _var_users(self, vid: str) -> List[str]:
        out = []
        for owner in list(self.g.nodes) + list(self.g.connections):
            for _, d in walk(owner):
                if d.get(TARGET_VARIABLE_ID) == vid:
                    out.append(self.g.owner_label(owner))
                    break
        return out

    def op_var_set(self, op: dict) -> None:
        var = self.local_var(op["name"])
        if "type" in op:
            self._var_retype(var, op["type"], "value" in op)
        if "value" in op:
            self._var_set_value(var, op["value"])
        if "public" in op:
            if op["public"]:
                var["_isPublic"] = True
                var[fsjson.TYPE] = var.pop(fsjson.TYPE)
            else:
                var.pop("_isPublic", None)

    def _var_retype(self, var: dict, type_text: str, value_given: bool) -> None:
        """Change a variable's type in place: its id, and so every reference to it, stays."""

        name = var.get("_name", "?")
        old = variable_value_type(var)
        new = self.b.user_type(type_text)
        qualified = self.b.types.assembly_qualified(new)
        new_type = f"NodeCanvas.Framework.Variable`1[[{qualified}]]"
        was_object = bool(variable_ref_slots(self.ws, var))
        old_value = var.get(VALUE)
        for k in ("_missingType", "_recoveryState"):
            var.pop(k, None)
        var.pop(fsjson.TYPE, None)
        var[fsjson.TYPE] = new_type
        if VALUE in var and not value_given:
            self._retype_value(var, old_value, new, was_object, name)
        users = self._var_users(var[VARIABLE_ID]) if var.get(VARIABLE_ID) else []
        if users:
            shown = self.ws.schema.display_pair(old, new) if old else ("?", new)
            self.notes.append(f"${name}: type {shown[0]} -> {shown[1]}; used by " + " ".join(users))
        if self.g.loaded.slot.bound:
            return
        links = [link for link in self.ws.subgraph_links() if link.path == self.g.loaded.slot.path]
        mapping = [
            link
            for link in links
            if any(m.get(SUBGRAPH_VARIABLE_ID) == var.get(VARIABLE_ID) for m in link.node.get(VARIABLE_MAP) or [])
        ]
        if mapping and (not old or bare_name(old) != bare_name(new)):
            for link in mapping:
                self.notes.append(
                    f"{link.parent.name} #{link.parent.nid(link.node)} maps ${name} and now stores the old type; "
                    f"`nodecanvas-cli lint {link.parent.name}` gives the fix"
                )
        elif links and var.get("_isPublic"):
            shown = ", ".join(f"{link.parent.name} #{link.parent.nid(link.node)}" for link in links)
            self.notes.append(f"${name} is public; parent graphs may map it, run lint on: " + shown)

    def _retype_value(self, var: dict, old: Any, new: str, was_object: bool, name: str) -> None:
        """Keep the stored value when it still means something for the new type, otherwise drop it and say so."""

        if was_object:
            if variable_ref_slots(self.ws, var):
                return  # still an object: the index stays valid
        elif isinstance(old, (bool, int, float, str)) and new in ALIASES.values():
            try:
                self._var_set_value(var, old)
                return
            except (BuildError, TypeError, ValueError):
                pass
        var.pop(VALUE, None)
        self.notes.append(f"${name}: the stored value does not fit the new type and was dropped")

    def _var_set_value(self, var: dict, value: Any) -> None:
        args = generic_args(fsjson.type_name(var))
        inner = args[0] if args else None
        lit = self.b.literal(value, inner, None) if inner else value
        keys = list(var)
        if is_default(lit):
            var.pop(VALUE, None)
        else:
            new = {VALUE: lit}
            new.update({k: var[k] for k in keys if k != VALUE})
            var.clear()
            var.update(new)

    def op_subgraph_set(self, op: dict) -> None:
        node = self.node(op["node"])
        fields = [n for n, _, _ in self.b.ordered_fields(node[fsjson.TYPE]) if n in NESTED_KEYS]
        key = op.get("field") or subgraph_field(node) or next(iter(fields), None)
        if not isinstance(key, str) or key not in NESTED_KEYS or (key not in fields and key not in node):
            raise OpError(f"#{self.nid(node)} has no such subgraph field")
        old_ref = self.g.subgraph_ref(node, key)
        old_sub = self.ws.ref_graph(old_ref) if old_ref is not None else None
        value = op["graph"]
        index = self.b.object_ref(value, SUBGRAPH_FIELDS[key])
        assigned = self.g.ref(index) if value is not None else None
        node[key] = {VALUE: index} if assigned and not assigned.is_null else {}
        ref = self.g.subgraph_ref(node, key)
        new_sub = self.ws.ref_graph(ref) if ref is not None else None
        if "map" in op:
            if new_sub is None:
                raise OpError("map requires an assigned graph")
            node[VARIABLE_MAP] = self._mapping(new_sub, op["map"])
        elif new_sub is None:
            node.pop(VARIABLE_MAP, None)
        elif node.get(VARIABLE_MAP):
            self._carry_mapping(node, old_sub, new_sub)

    def _carry_mapping(self, node: dict, old_sub: Optional[Graph], new_sub: Graph) -> None:
        """Mappings target variable ids of one graph: after a swap, keep the ones the new graph has the same
        variable for (same name and type) and drop the rest."""
        old_names = {v.get(VARIABLE_ID): v for v in old_sub.variables.values()} if old_sub is not None else {}
        new_ids = {v.get(VARIABLE_ID) for v in new_sub.variables.values()}
        kept, dropped = [], []
        for m in node[VARIABLE_MAP]:
            sid = m.get(SUBGRAPH_VARIABLE_ID)
            if sid in new_ids:
                kept.append(m)
                continue
            was = old_names.get(sid)
            same = new_sub.var_by_name(was["_name"]) if was and was.get("_name") else None
            if same is not None and was is not None and same.get(fsjson.TYPE) == was.get(fsjson.TYPE):
                m[SUBGRAPH_VARIABLE_ID] = same.get(VARIABLE_ID)
                kept.append(m)
            else:
                dropped.append("$" + was.get("_name", "?") if was is not None else str(sid)[:8])
        node[VARIABLE_MAP] = kept
        if dropped:
            self.notes.append(
                f"subgraph-set #{self.nid(node)}: {new_sub.name} has no matching variable for mapping(s) "
                + ", ".join(dropped)
                + "; removed"
            )

    def _mapped_subgraph(self, node: dict) -> Graph:
        field = subgraph_field(node)
        ref = self.g.subgraph_ref(node, field)
        if field is None or ref is None or ref.is_null:
            raise OpError(f"#{self.nid(node)} has no assigned subgraph")
        sub = self.ws.ref_graph(ref)
        if sub is None:
            raise OpError(f"#{self.nid(node)}: the subgraph asset cannot be loaded")
        problem = subgraph_issue(sub, field, check_variables=True)
        if problem:
            raise OpError(problem[1])
        return sub

    def op_prune_mapping(self, op: dict) -> None:
        """Remove just the obsolete target reported by lint, checking it again at edit time."""
        node = self.node(op["node"])
        sub = self._mapped_subgraph(node)
        target = op["variableId"]
        if not isinstance(target, str) or not target.strip():
            raise OpError("variableId must be a non-empty string")
        if sub.var_by_id(target) is not None:
            raise OpError(f"{sub.name} still declares variable {target}")
        entries = node.get(VARIABLE_MAP) or []
        kept = [m for m in entries if m.get(SUBGRAPH_VARIABLE_ID) != target]
        if len(kept) == len(entries):
            raise OpError(f"#{self.nid(node)} has no mapping to {target}")
        node[VARIABLE_MAP] = kept

    def op_map(self, op: dict) -> None:
        node = self.node(op["node"])
        sub = self._mapped_subgraph(node)
        if op.get("auto"):
            self._auto_map(node, sub)
            return
        node[VARIABLE_MAP] = self._mapping(sub, op["map"])

    def _auto_map(self, node: dict, sub: Graph) -> None:
        """Map the subgraph's public variables to same-named, same-typed parent variables."""

        usage = used_variables(sub, sub.nodes + sub.connections)
        entries = list(node.get(VARIABLE_MAP) or [])
        have = {m.get(SUBGRAPH_VARIABLE_ID) for m in entries}
        matched, skipped = [], []
        for sname, sv in sub.variables.items():
            if not sv.get("_isPublic") or "VariableSeperator" in fsjson.type_name(sv) or sv.get(VARIABLE_ID) in have:
                continue
            pv = self.g.var_by_name(sname)
            if pv is None or pv.get(fsjson.TYPE) != sv.get(fsjson.TYPE):
                skipped.append(sname)
                continue
            mode = usage.get(sv[VARIABLE_ID], "r")
            arrow = "<->" if mode == "rw" else ("->" if mode == "w" else "<-")
            entries.extend(self._mapping(sub, {sname: f"{arrow}${pv['_name']}"}))
            matched.append(f"{sname}{arrow.replace('<->', '↔').replace('<-', '←').replace('->', '→')}${pv['_name']}")
        node[VARIABLE_MAP] = entries
        self.notes.append(
            f"map auto #{self.nid(node)}: mapped {', '.join(matched) or 'nothing'}"
            + (f"; no matching parent variable for {', '.join('$' + s for s in skipped)}" if skipped else "")
        )

    def _mapping(self, sub_graph, mapping: Dict[str, Any]) -> list:
        try:
            return self.b.mapping(sub_graph, mapping)
        except BuildError as e:
            raise OpError(str(e)) from e

    def op_set_start(self, op: dict) -> None:
        node = self.node(op["node"])
        idx = int(self.nid(node))
        if idx == 0:
            return
        if self.g.kind == "bt" and self.g.parents(node):
            raise OpError("the root of a Behaviour Tree cannot have a parent")
        self.g.make_prime(node)

    def op_transition_add(self, op: dict) -> None:
        if self.g.kind != "fsm":
            raise OpError("transition-add is for FSMs; use connect")
        self.op_connect(op)

    def op_transition_remove(self, op: dict) -> None:
        if self.g.kind != "fsm":
            raise OpError("transition-remove is for FSMs; use disconnect")
        self.op_disconnect(op)

    def op_choice_add(self, op: dict) -> None:
        node = self.node(op["node"])
        if simple_name(fsjson.type_name(node)) != "MultipleChoiceNode":
            raise OpError("choice-add works on MultipleChoiceNode")
        if node.get("availableChoices") is None:
            node["availableChoices"] = []
        choices = node["availableChoices"]
        linked = len(self.g.out.get(self.nid(node), []))
        index = op.get("index", linked if op.get("to") is not None else len(choices))
        if op.get("to") is not None and not 0 <= index <= linked:
            raise OpError(f"with 'to', index must be 0..{linked} (the choices linked so far)")
        if op.get("to") is None and not linked <= index <= len(choices):
            raise OpError(f"without 'to', index must be {linked}..{len(choices)}: choices before it are linked")
        choice: Dict[str, Any] = {}
        statement = {"_text": op.get("text", "")}
        if op.get("meta"):
            statement["_meta"] = op["meta"]
        choice["statement"] = statement
        if op.get("condition") is not None:
            choice["condition"] = self.b.task(op["condition"], "condition")
        choices.insert(index, choice)
        if op.get("to") is not None:
            dst = self.node(op["to"])
            c = self._new_connection(node, dst)
            self._insert_connection(c, node, index)

    def op_choice_remove(self, op: dict) -> None:
        node = self.node(op["node"])
        if simple_name(fsjson.type_name(node)) != "MultipleChoiceNode":
            raise OpError("choice-remove works on MultipleChoiceNode")
        choices = node.get("availableChoices") or []
        number = op.get("choice")
        if type(number) is not int or not 1 <= number <= len(choices):
            raise OpError(f"choice must be 1..{len(choices)} (as numbered by show)")
        choices.pop(number - 1)
        kids = self.g.out.get(self.nid(node), [])
        if number - 1 < len(kids):
            self.g.connections.pop(self.g.connection_index(kids[number - 1]))
            self.g.reindex()

    def op_layout(self, op: dict) -> None:
        self.relayout_roots.append(self.node(op.get("node", "0")))

    def op_simplify(self, op: dict) -> None:
        """Unwrap Merge nodes that no longer join branches (one parent or none, one child)."""
        scope = self.lay.subtree(self.node(op["node"])) if op.get("node") is not None else None
        while True:
            pool = scope if scope is not None else list(self.g.nodes)
            target = next(
                (
                    n
                    for n in pool
                    if self.g.contains(n)
                    and simple_name(fsjson.type_name(n)) == "Merge"
                    and len(self.g.parents(n)) <= 1
                    and len(self.g.children(n)) == 1
                ),
                None,
            )
            if target is None:
                return
            alias = f"__simplify_{id(target)}"
            self.handles[alias] = target
            self.op_unwrap({"node": alias})

    # ------------------------------------------------------------------ positions

    def _measure(self) -> None:
        """Node sizes for this layout: taken after all operations, since a task's text sets its node's width."""
        if self.ws.config.layout.sizing == "content":
            self.lay.sizes = {**workspace_sizes(self.ws, self.g), **self.measured}

    def sizes_note(self) -> str:
        if self.ws.config.layout.sizing != "content":
            return ""
        unity = sum(1 for n in self.g.nodes if id(n) in self.measured)
        estimated = len(self.g.nodes) - unity
        parts = ([f"unity {unity}"] if unity else []) + ([f"estimated {estimated}"] if estimated else [])
        return "sizes: " + ", ".join(parts)

    def layout(self) -> None:
        alive = self.g.contains
        self._measure()
        for wrapper, below in self.wrap_shifts:
            if alive(wrapper):
                dy = self.lay.child_shift(wrapper)
                for m in below:
                    if alive(m):
                        x, y = self.lay.coordinates(m)
                        self.lay.set(m, x, y + dy)
        if self.g.kind != "bt":
            for n in self.place_roots:
                if alive(n) and self.lay.pos(n) is None:
                    self.lay.place_flat(n)
            return
        pending = {id(n) for n in self.place_roots}
        positioned = {id(n) for n in self.g.nodes if id(n) not in pending}
        roots = sorted((n for n in self.place_roots if alive(n)), key=lambda n: len(self.lay.ancestors(n)))
        for n in roots:
            self.lay.place(n, positioned)
        for n in self.place_roots + self.check_roots:
            if alive(n):
                self.lay.resolve(n)
        for n in self.relayout_roots:
            if alive(n):
                self.lay.relayout(n)
        for root in self.place_roots + self.check_roots + self.relayout_roots:
            if alive(root):
                self.op_moved |= {id(m) for m in self.lay.subtree(root)}

    def layout_summary(self) -> Optional[str]:
        """Which nodes got positions: created, moved by an operation, or shifted to make room."""
        new, moved, shifted = [], [], {}
        for n in self.g.nodes:
            old, cur = self.before.get(id(n)), self.lay.pos(n)
            if id(n) not in self.before:
                new.append(n)
            elif old != cur and cur is not None:
                if id(n) in self.op_moved:
                    moved.append(n)
                else:
                    shifted[id(n)] = (n, (cur[0] - (old or (0, 0))[0], cur[1] - (old or (0, 0))[1]))
        if not (new or moved or shifted):
            return None
        groups = []
        for n, delta in shifted.values():
            p = self.lay.parent(n)
            if p is not None and id(p) in shifted and shifted[id(p)][1] == delta:
                continue
            size = sum(1 for m in self.lay.subtree(n) if id(m) in shifted and shifted[id(m)][1] == delta)
            groups.append((int(self.nid(n)), size, delta))
        groups.sort()
        head = (
            f"layout: placed {len(new)} new, moved {len(moved)} by the edit, "
            f"shifted {len(shifted)} existing to make room"
        )
        note = self.sizes_note()
        tail = f"\n  {note}" if note else ""
        if not groups:
            return head + tail
        parts = [
            f"#{nid}" + (f" subtree ({size} nodes)" if size > 1 else "") + f" {_signed(d[0])},{_signed(d[1])}"
            for nid, size, d in groups
        ]
        return head + ":\n  " + "\n  ".join(parts) + tail


OPS = {
    "add": Editor.op_add,
    "remove": Editor.op_remove,
    "move": Editor.op_move,
    "wrap": Editor.op_wrap,
    "unwrap": Editor.op_unwrap,
    "replace": Editor.op_replace,
    "connect": Editor.op_connect,
    "disconnect": Editor.op_disconnect,
    "disable": Editor.op_disable,
    "set": Editor.op_set,
    "unset": Editor.op_unset,
    "var-add": Editor.op_var_add,
    "var-rename": Editor.op_var_rename,
    "var-remove": Editor.op_var_remove,
    "var-set": Editor.op_var_set,
    "var-move": Editor.op_var_move,
    "subgraph-set": Editor.op_subgraph_set,
    "map": Editor.op_map,
    "prune-mapping": Editor.op_prune_mapping,
    "set-start": Editor.op_set_start,
    "transition-add": Editor.op_transition_add,
    "transition-remove": Editor.op_transition_remove,
    "choice-add": Editor.op_choice_add,
    "choice-remove": Editor.op_choice_remove,
    "layout": Editor.op_layout,
    "simplify": Editor.op_simplify,
}


def _signed(v: float) -> str:
    v = int(v) if float(v).is_integer() else v
    return f"+{v}" if v > 0 else str(v)


def _parse_path(path) -> list:
    if isinstance(path, list):
        parts = path
    elif isinstance(path, str) and re.fullmatch(r"[^.\[\]]+(?:\.[^.\[\]]+|\[\d+\])*", path):
        parts = [int(p) if p.isdigit() else p for p in re.findall(r"[^.\[\]]+", path)]
    else:
        raise OpError(f"invalid field path {path!r}")
    if not parts or any(not ((isinstance(p, str) and p) or (type(p) is int and p >= 0)) for p in parts):
        raise OpError(f"invalid field path {path!r}")
    if parts[0] in STRUCTURAL_FIELDS:
        raise OpError(f"{parts[0]} is structural; use replace or connection operations")
    return parts


def _validate_op(ed: Editor, op: dict) -> None:
    if "id" in op and op["op"] in ("add", "wrap"):
        key = op["id"]
        if not isinstance(key, str) or not key.strip() or key.startswith("#") or key in ed.handles:
            raise OpError(f"expected a unique node id, got {key!r}")
    for flag in ("public", "recursive", "raw", "force", "auto"):
        if flag in op and not isinstance(op[flag], bool):
            raise OpError(f"{flag} must be a boolean")
    for key in ("name", "type", "text", "meta"):
        if key in op and not isinstance(op[key], str):
            raise OpError(f"{key} must be a string")
    if op["op"] == "disable" and "value" in op and type(op["value"]) is not bool:
        raise OpError("disable value must be a boolean")
    if "index" in op and op["index"] is not None and type(op["index"]) is not int:
        raise OpError("index must be an integer")


def apply_ops(ws, g: Graph, ops: List[dict], measured: Optional[Dict[int, Size]] = None) -> Editor:
    if not isinstance(ops, list):
        raise OpError("expected an operation or a JSON array of operations")
    g.require_valid_links()
    ed = Editor(ws, g, measured)
    for i, op in enumerate(ops):
        if not isinstance(op, dict) or not isinstance(op.get("op"), str):
            raise OpError(f"op #{i}: expected an object with a string 'op' field")
        name = op["op"]
        fn = OPS.get(name)
        if fn is None:
            raise OpError(f"op #{i}: unknown op {name!r}; known: {', '.join(OPS)}")
        try:
            _validate_op(ed, op)
            fn(ed, op)
        except (OpError, BuildError, GraphError) as e:
            raise OpError(f"op #{i} ({name}): {e}") from e
        except (KeyError, IndexError, TypeError, ValueError) as e:
            raise OpError(f"op #{i} ({name}): bad arguments ({type(e).__name__}: {e})") from e
    # During a batch connections already use the new indices. Renumbering below writes final $ids.
    g.validate(check_ids=False)
    ed.validate_structure()
    ed.layout()
    ed.b.normalize(g.nodes)
    ed.b.normalize(g.connections)
    g.renumber()
    for ref in prune_refs(ws, g):
        ed.notes.append(f"removed the unused object reference to {ws.ref_display(ref)}")
    return ed


def _var_snapshot(ws, g: Graph) -> Dict[str, dict]:
    r = ws.renderer(g)
    out = {}
    for name, v in g.variables.items():
        t = var_type(v, ws.schema)
        val = r.literal(v[VALUE], t) if VALUE in v else None
        out[v.get(VARIABLE_ID) or name] = {"name": name, "type": t, "value": val, "pub": bool(v.get("_isPublic"))}
    return out


def _var_line(s: dict) -> str:
    if s["type"] == "VariableSeperator":
        return f"-- {s['name']} --"
    val = f" = {s['value']}" if s["value"] is not None else ""
    return f"${s['name']}: {s['type']}{val}{' pub' if s['pub'] else ''}"


def var_diff(before: Dict[str, dict], after: Dict[str, dict]) -> List[str]:
    """Blackboard changes matched by variable id: added, removed, renamed, retyped, revalued, (un)published."""
    out = []
    for vid, a in after.items():
        b = before.get(vid)
        if b is None:
            out.append("+ " + _var_line(a))
            continue
        changes = []
        if a["name"] != b["name"]:
            changes.append(f"renamed from ${b['name']}")
        if a["type"] != b["type"]:
            changes.append(f"type {b['type']} -> {a['type']}")
        if a["value"] != b["value"]:
            changes.append(f"value {b['value'] or 'default'} -> {a['value'] or 'default'}")
        if a["pub"] != b["pub"]:
            changes.append("private -> pub" if a["pub"] else "pub -> private")
        if changes:
            out.append(f"~ ${a['name']}: " + "; ".join(changes))
    out += ["- " + _var_line(b) for vid, b in before.items() if vid not in after]
    return ["vars:"] + out if out else []


def cmd_apply(ws, a) -> int:
    g = ws.graph(a.graph, a.kind)
    text = sys.stdin.read() if a.ops == "-" else Path(a.ops).read_text(encoding="utf-8")
    try:
        ops = fsjson.load_input(text.removeprefix("\ufeff"))
    except (ValueError, RecursionError) as e:
        print(f"error: ops are not valid JSON: {e}", file=sys.stderr)
        return 1
    if isinstance(ops, dict):
        ops = [ops]

    def view():
        r = ws.renderer(g)
        r.positions = a.positions
        return render_graph(g, r, with_header=False, hide_ids=True)

    before_lines = view()
    before_vars = _var_snapshot(ws, g)
    before_lint = lint_graph(ws, g)

    before_calls = call_args(g)
    snapshot = (copy.deepcopy(g.data), list(g.refs))
    try:
        ed = apply_ops(ws, g, ops)
    except OpError as e:
        g.data.clear()
        g.data.update(snapshot[0])
        g.refs[:] = snapshot[1]
        g.reindex()
        print(f"error: {e}", file=sys.stderr)
        return 1
    after_lines = view()
    diff = list(difflib.unified_diff(before_lines, after_lines, "before", "after", n=1, lineterm=""))
    diff += var_diff(before_vars, _var_snapshot(ws, g))
    print("\n".join(diff) if diff else "(no visible change)")
    summary = ed.layout_summary()
    if summary:
        print(summary)
    for note in ed.notes:
        print(note)
    for line in lost_bindings_by_identity(before_calls, g):
        print(f"warning: lost binding: {line}")
    new_errors = [i for i in introduced_issues(before_lint, lint_graph(ws, g)) if i.severity == ERROR]
    for i in new_errors:
        print("lint: " + i.line())
    if new_errors and not a.force:
        print("not saved: the edit introduces lint errors (use --force to save anyway)", file=sys.stderr)
        return 1
    if a.dry_run:
        print("dry run: nothing written")
        return 0
    ws.save(g)
    print(f"saved {g.loaded.slot.address} (node ids renumbered; run `nodecanvas-cli show` for the new ids)")
    return 0


def register(sub) -> None:
    s = sub.add_parser("apply", help="apply a JSON batch of edit operations to a graph")
    s.add_argument("graph")
    s.add_argument("ops", help="path to a JSON file with operations, or - for stdin")
    s.add_argument("--dry-run", action="store_true", help="show the result without writing")
    s.add_argument("--force", action="store_true", help="save even if new lint errors appear")
    s.add_argument("--positions", action="store_true", help="include editor coordinates in the before/after diff")
    s.add_argument("--kind", choices=["bt", "fsm", "dt"], help="pick the graph of this kind when the name is ambiguous")
    s.set_defaults(func=cmd_apply)
