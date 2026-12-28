"""Checks for reflection task bindings (``method`` + ``parameters``) with ready-to-apply fixes."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import fsjson
from .model import Graph, subtree, walk
from .schema import bare_name, simple_name, variable_value_type
from .serialized import NODE_UID, TARGET_VARIABLE_ID, VALUE, VARIABLE_ID, is_connection, source_id, target_id
from .spec import Speccer
from .typedwalk import used_variables
from .typerel import REASONS, UNITY_VALUE_TYPES, is_assignable, relation, severity

PRIMITIVES = {
    "System.Boolean",
    "System.Single",
    "System.Double",
    "System.Int32",
    "System.Int64",
    "System.String",
    "System.Byte",
    "System.Char",
    "System.UInt32",
    "System.Int16",
}


def _strip(t: str) -> str:
    return t.split(",")[0].strip() if "[[" not in t else t


def is_reference_type(schema, type_name: str) -> bool:
    """Classes and Unity objects (null is a meaningful value); not primitives, strings, structs or enums."""
    t = _strip(type_name)
    if t in PRIMITIVES or t.startswith("System.Nullable") or "[[" in t:
        return False
    if t.startswith("UnityEngine."):
        return t.split(".")[-1] not in UNITY_VALUE_TYPES
    decl = schema.find(t)
    return decl is not None and decl.kind in ("class", "interface", "record")


assignable = is_assignable


def _path_str(path: Tuple) -> str:
    return ".".join(str(p) for p in path)


def operation_target(g: Graph, owner: dict) -> Dict[str, Any]:
    if is_connection(owner):
        return {"from": source_id(owner), "to": target_id(owner)}
    return {"node": g.nid(owner)}


def check_task(ws, g: Graph, owner: dict, path: Tuple, task: dict) -> Iterable[Tuple[str, str, str, Optional[dict]]]:
    """Yield ``(severity, code, message, fix_op)`` for one reflection task."""
    method = task.get("method")
    params = task.get("parameters")
    if not isinstance(method, dict) or not isinstance(params, list):
        return
    base = (method.get("_baseInfo") or "").split("|")
    if len(base) < 2:
        return
    type_name, member = base[0], base[1]
    sig = [s for s in (method.get("_paramsInfo") or "").split("|") if s] if method.get("_paramsInfo") else []
    label = f"{simple_name(type_name)}.{member}"
    schema = ws.schema

    # stored argument types that differ from the bound overload
    mismatch = [
        k
        for k, p in enumerate(params)
        if isinstance(p, dict) and p.get("_type") and k < len(sig) and _strip(p["_type"]) != _strip(sig[k])
    ]
    if mismatch:
        k = mismatch[0]
        msg = (
            f"argument {k + 1} of {label} is stored as {schema.display_pair(params[k]['_type'], sig[k])[0]} "
            f"but the bound overload takes {schema.display_pair(params[k]['_type'], sig[k])[1]}"
        )
        fix = None
        better = _fitting_overload(ws, g, type_name, member, params, sig)
        if better is not None:
            msg += f"; overload {member}({', '.join(simple_name(p) for p in better)}) fits the arguments"
            fix = retarget_fix(ws, g, owner, path, task, better)
        yield "warning", "arg-type-mismatch", msg, fix

    # variable bound to a parameter of an incompatible type (both types known)
    for k, p in enumerate(params):
        if not isinstance(p, dict) or not p.get(TARGET_VARIABLE_ID) or k >= len(sig) or k in mismatch:
            continue
        var = g.var_by_id(p[TARGET_VARIABLE_ID])
        vt = variable_value_type(var) if var is not None else None
        pt = _strip(sig[k])
        if var is None or not vt:
            continue
        rel = relation(schema, vt, pt)
        level = severity(rel, vt, pt)
        if level is None:
            continue
        shown_v, shown_p = schema.display_pair(vt, pt)
        msg = (
            f"argument {k + 1} of {label} is ${var.get('_name')} ({shown_v}) "
            f"but the parameter takes {shown_p}: {REASONS[rel]}"
        )
        better = _fitting_overload(ws, g, type_name, member, params, sig)
        fix = None
        if better is not None:
            msg += f"; overload {member}({', '.join(simple_name(x) for x in better)}) fits the arguments"
            fix = retarget_fix(ws, g, owner, path, task, better)
        yield level, "arg-type-mismatch", msg, fix

    # empty object arguments
    for k, p in enumerate(params):
        if not isinstance(p, dict) or p.get("_name") or p.get(TARGET_VARIABLE_ID) or VALUE in p:
            continue
        t = p.get("_type") or (sig[k] if k < len(sig) else None)
        if not t or not is_reference_type(schema, t):
            continue
        cands = _scoped_candidates(
            g, owner, [v for v in g.variables.values() if assignable(schema, variable_value_type(v), t)]
        )
        where = f"argument {k + 1} of {label}"
        if cands:
            best = cands[0]
            names = ", ".join("$" + v.get("_name", "?") for v in cands[:3])
            fix = dict(
                operation_target(g, owner),
                op="set",
                path=_path_str(path + ("parameters", k)),
                raw=True,
                value={
                    "_type": p.get("_type") or _strip(t),
                    "_name": best["_name"],
                    TARGET_VARIABLE_ID: best[VARIABLE_ID],
                },
            )
            yield (
                "info",
                "null-arg",
                f"{where} ({schema.display(t)}) is empty (null is passed); if unintended, did you mean {names}?",
                fix,
            )
        else:
            yield ("info", "null-arg", f"{where} ({schema.display(t)}) is empty (null is passed)", None)

    agent = task.get("overrideAgent")
    if (
        isinstance(agent, dict)
        and agent.get("_type")
        and not (agent.get("_name") or agent.get(TARGET_VARIABLE_ID) or VALUE in agent)
    ):
        cands = [v for v in g.variables.values() if assignable(schema, variable_value_type(v), agent["_type"])]
        hint = f"; did you mean {', '.join('$' + v.get('_name', '?') for v in cands[:3])}?" if cands else ""
        yield ("warning", "null-agent", f"{label} overrides the agent with an empty variable{hint}", None)


def _scoped_candidates(g: Graph, owner: dict, cands: List[dict]) -> List[dict]:
    """Order fitting variables by scope: the ``current`` of the nearest enclosing Iterate first, then
    variables written earlier on the way from the root (nearest first), then the rest."""
    if is_connection(owner) or not cands:
        return cands

    ranked: List[str] = []
    seen = {id(owner)}
    child, cur = owner, g.first_parent(owner)
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        cv = cur.get("current") if simple_name(fsjson.type_name(cur)) == "Iterator" else None
        if isinstance(cv, dict) and cv.get(TARGET_VARIABLE_ID):
            ranked.append(cv[TARGET_VARIABLE_ID])
        kids = g.children(cur)
        earlier = kids[: next((i for i, kid in enumerate(kids) if kid is child), 0)]
        for sib in reversed(earlier):
            sub = subtree(g, sib)
            ranked += [vid for vid, mode in used_variables(g, sub).items() if "w" in mode]
        child, cur = cur, g.first_parent(cur)
    order = {vid: i for i, vid in reversed(list(enumerate(ranked)))}
    return sorted(cands, key=lambda v: order.get(v.get(VARIABLE_ID, ""), len(ranked)))


@dataclass
class CallBinding:
    variable_id: str
    name: str

    def matches(self, other: CallBinding) -> bool:
        if self.variable_id and other.variable_id:
            return self.variable_id == other.variable_id
        return bool(self.name and self.name == other.name)

    @property
    def label(self) -> str:
        return f"${self.name or self.variable_id}"


@dataclass
class ReflectedCall:
    owner: dict
    path: Tuple
    task_type: str
    member: Tuple[str, str]
    signature: Tuple[str, Tuple[str, ...], Tuple[str, ...]]
    arguments: Optional[list]
    bindings: Dict[str, CallBinding]

    def describe(self) -> str:
        returns, params, generics = self.signature
        generic = f"<{', '.join(generics)}>" if generics else ""
        return f"{'.'.join(self.member)}{generic}({', '.join(params)})" + (f" -> {returns}" if returns else "")


def reflected_calls(g: Graph) -> Iterable[ReflectedCall]:
    for owner in list(g.nodes) + list(g.connections):
        for path, task in walk(owner):
            method = task.get("method")
            base = method.get("_baseInfo") if isinstance(method, dict) else None
            if not isinstance(base, str) or "|" not in base:
                continue
            declaring, member, *returns = base.split("|")
            if not declaring or not member:
                continue
            args = task.get("parameters")
            args = args if isinstance(args, list) else None
            fields = {f"argument {i + 1}": param for i, param in enumerate(args or [])}
            fields.update(
                (label, task.get(key))
                for key, label in (
                    ("parameter", "argument 1"),
                    ("returnValue", "return value"),
                    ("checkValue", "comparison value"),
                )
                if key in task
            )
            bindings = {}
            for slot, param in fields.items():
                if not isinstance(param, dict):
                    continue
                vid = param.get(TARGET_VARIABLE_ID) or ""
                var = g.var_by_id(vid) if vid else None
                name = (var or param).get("_name") or ""
                if vid or name:
                    bindings[slot] = CallBinding(vid, name)
            yield ReflectedCall(
                owner,
                path,
                fsjson.type_name(task),
                (bare_name(declaring), member),
                (
                    bare_name(returns[0]) if returns and returns[0] else "",
                    tuple(bare_name(t) for t in (method.get("_paramsInfo") or "").split("|") if t),
                    tuple(bare_name(t) for t in (method.get("_genericArgumentsInfo") or "").split("|") if t),
                ),
                args,
                bindings,
            )


def call_args(g: Graph) -> Dict[Tuple, Tuple[str, List[Optional[str]]]]:
    """The argument view used by the apply and diff summaries."""
    out = {}
    for call in reflected_calls(g):
        if call.arguments is None:
            continue
        args = []
        for i, p in enumerate(call.arguments):
            bound = call.bindings.get(f"argument {i + 1}")
            args.append(bound.label if bound else (None if isinstance(p, dict) and VALUE not in p else "literal"))
        t, member = call.member
        out[(id(call.owner), call.path)] = (f"{simple_name(t)}.{member}", args)
    return out


def saved_binding_losses(old: Graph, new: Graph) -> Iterable[Tuple[str, str]]:
    """Losses on unambiguously paired calls whose serialized signature changed."""

    def calls_by_key(g):
        groups: Dict[tuple, List[ReflectedCall]] = {}
        for call in reflected_calls(g):
            uid = call.owner.get(NODE_UID)
            owner_type = fsjson.type_name(call.owner)
            kind = "connection" if is_connection(call.owner) else "node"
            key = (kind, uid, owner_type, call.path, call.task_type, call.member)
            groups.setdefault(key, []).append(call)
        return groups

    baseline = calls_by_key(old)
    for key, candidates in calls_by_key(new).items():
        previous = baseline.get(key, [])
        if len(candidates) != 1 or len(previous) != 1:
            continue
        before, after = previous[0], candidates[0]
        if before.signature == after.signature:
            continue
        remaining = dict(after.bindings)
        unmatched = {}
        for slot, binding in before.bindings.items():
            if slot in remaining and binding.matches(remaining[slot]):
                del remaining[slot]
            else:
                unmatched[slot] = binding
        for slot, binding in unmatched.items():
            moved = next(
                (
                    other
                    for other, target in remaining.items()
                    if slot.startswith("argument ") and other.startswith("argument ") and binding.matches(target)
                ),
                None,
            )
            if moved is not None:
                del remaining[moved]
            elif slot not in after.bindings:
                yield (
                    new.owner_label(after.owner),
                    (f"{slot} lost {binding.label} since HEAD ({before.describe()} => {after.describe()})"),
                )


def lost_bindings_by_identity(before: Dict, g: Graph) -> List[str]:
    """Arguments that were bound to a variable before an edit and are empty after it (same node object)."""
    after = call_args(g)
    lines = []
    for key, (member, args) in after.items():
        old = before.get(key)
        if old is None or old[0] != member:
            continue
        for k, (a, b) in enumerate(zip(old[1], args)):
            if a and a.startswith("$") and b is None:
                owner = next((o for o in list(g.nodes) + list(g.connections) if id(o) == key[0]), None)
                where = g.owner_label(owner) if owner is not None else "?"
                lines.append(f"{where} {member} argument {k + 1}: {a} -> empty")
    return lines


def lost_bindings_by_member(old_g: Graph, new_g: Graph) -> List[str]:
    """Per member and argument position: more empty arguments and fewer bound ones than before."""

    def tally(g):
        t: Dict[Tuple[str, int], List[int]] = {}
        names: Dict[Tuple[str, int], set] = {}
        for member, args in call_args(g).values():
            for k, a in enumerate(args):
                c = t.setdefault((member, k), [0, 0])
                if a is None:
                    c[1] += 1
                elif a.startswith("$"):
                    c[0] += 1
                    names.setdefault((member, k), set()).add(a)
        return t, names

    (old, old_names), (new, _) = tally(old_g), tally(new_g)
    lines = []
    for key, (bound, empty) in new.items():
        ob, oe = old.get(key, [0, 0])
        if empty > oe and bound < ob:
            was = ", ".join(sorted(old_names.get(key, [])))
            lines.append(f"{key[0]} argument {key[1] + 1}: {empty - oe} call(s) lost their variable (was {was})")
    return lines


def _fitting_overload(
    ws, g: Graph, type_name: str, member: str, params: List[dict], sig: List[str]
) -> Optional[List[str]]:
    schema = ws.schema
    actual = []
    for k, p in enumerate(params):
        var = g.var_by_id(p.get(TARGET_VARIABLE_ID)) if isinstance(p, dict) and p.get(TARGET_VARIABLE_ID) else None
        actual.append(
            variable_value_type(var) if var is not None else (p.get("_type") if isinstance(p, dict) else None)
        )
    fits = []
    for o in schema.overloads(type_name, member, len(params)):
        decl = schema.find(type_name)
        full = [ws_full(ws, t, decl) for t in o["params"]]
        if [_strip(f) for f in full] == [_strip(s) for s in sig]:
            continue
        if all(a is None or assignable(schema, a, f) for a, f in zip(actual, full)):
            fits.append(o["params"])
    return fits[0] if len(fits) == 1 else None


def ws_full(ws, type_text: str, ctx) -> str:
    return ws.types.full(type_text, ctx)


def retarget_fix(ws, g: Graph, owner: dict, path: Tuple, task: dict, overload: List[str]) -> Optional[dict]:
    sp = Speccer(ws, g)
    kind = {"ExecuteFunction_Multiplatform": "call", "CheckFunction_Multiplatform": "check"}.get(
        simple_name(fsjson.type_name(task))
    )
    if kind is None:
        return None
    try:
        spec = sp.reflection(copy.deepcopy(task), kind)
    except (KeyError, ValueError, IndexError):
        return None
    args = []
    for p in task.get("parameters") or []:
        ref = sp.var_ref(p) if isinstance(p, dict) and (p.get("_name") or p.get(TARGET_VARIABLE_ID)) else None
        args.append(ref if isinstance(ref, str) else sp.param(p, p.get("_type"), None))
    spec["args"] = args
    spec["overload"] = [simple_name(t) for t in overload]
    return dict(operation_target(g, owner), op="set", path=_path_str(path), value=spec)
