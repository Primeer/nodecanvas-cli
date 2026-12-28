"""Text views of whole graphs: tree for BT, state list for FSM, script for Dialogue Trees."""

from __future__ import annotations

from typing import Callable, List, Optional, Set

from . import fsjson
from .model import Graph
from .render import Renderer
from .schema import generic_args, short_generic, simple_name
from .serialized import NODE_UID, alias_generic, jump_target, target_id


def header(g: Graph, r: Renderer, with_vars: bool = True) -> List[str]:
    kind = {"bt": "BT", "fsm": "FSM", "dt": "DT"}.get(g.kind, simple_name(g.type))
    flags = []
    dd = g.data.get("derivedData") or {}
    if g.kind == "bt":
        flags.append("repeat" if dd.get("repeat", True) else "once")
        if dd.get("updateInterval"):
            flags.append(f"interval={dd['updateInterval']}")
    lines = [f"{g.name}  [{', '.join([kind] + flags)}]  {g.loaded.slot.address}  nodes={len(g.nodes)}"]
    if with_vars and g.variables:
        vs = []
        for name, v in g.variables.items():
            t = var_type(v, r.schema)
            if t == "VariableSeperator":
                vs.append(f"[{name}]")
                continue
            vs.append(f"{name}:{t}{'(pub)' if v.get('_isPublic') else ''}")
        lines.append("vars: " + "  ".join(vs))
    if g.kind == "dt":
        actors = g.actors
        if actors:
            lines.append("actors: " + ", ".join((a.get("_keyName") or "?") for a in actors))
    return lines


def var_type(v: dict, schema=None) -> str:
    t = fsjson.type_name(v)
    if "MissingVariableType" in t:
        mt = v.get("_missingType", "?")
        if schema is not None and schema.resolves(mt, by_name=True):
            return alias_generic(_value_type(mt, schema)) + "(recovered)"
        return "MISSING " + short_generic(mt)
    return alias_generic(_value_type(t, schema))


def _value_type(t: str, schema) -> str:
    """The value type of a ``Variable<T>`` (or the type itself) as it should read."""
    if simple_name(t) == "Variable" and generic_args(t):
        t = generic_args(t)[0]
    return schema.display(t) if schema is not None else short_generic(t)


def _conn_prefix(g: Graph, r: Renderer, parent: Optional[dict], node: dict, index: int) -> str:
    if parent is None:
        return ""
    c = g.connection(parent, node)
    tags = []
    if c is not None and c.get("_isDisabled"):
        tags.append("[off]")
    if simple_name(fsjson.type_name(parent)) == "ProbabilitySelector":
        w = parent.get("childWeights") or []
        if index < len(w):
            tags.append(f"(w={r.param(w[index], 'BBParameter<float>')})")
    return " ".join(tags) + (" " if tags else "")


def tree(
    g: Graph,
    r: Renderer,
    root_id: Optional[str] = None,
    depth: Optional[int] = None,
    expand: Optional[Callable[[dict], Optional[List[str]]]] = None,
    hide_ids: bool = False,
) -> List[str]:
    lines: List[str] = []
    printed: Set[str] = set()

    def visit(start: dict, parent: Optional[dict], index: int) -> None:
        stack = [(start, "", "", parent, index, 0)]
        while stack:
            node, prefix, tail_prefix, parent, index, level = stack.pop()
            nid = g.nid(node)
            label = _conn_prefix(g, r, parent, node, index)
            if nid in printed:
                lines.append(f"{prefix}#{nid} ↑ (see above)")
                continue
            printed.add(nid)
            display = "" if hide_ids else nid
            lines.append(f"{prefix}{label}#{display} {_with_pos(r.node_label(node), r, node)}")
            if expand is not None:
                lines.extend(f"{tail_prefix}┆ {s}" for s in expand(node) or [])
            kids = g.children(node)
            if depth is not None and level >= depth:
                if kids:
                    lines.append(f"{tail_prefix}└─ … {len(kids)} children")
                continue
            for i in reversed(range(len(kids))):
                last = i == len(kids) - 1
                stack.append(
                    (
                        kids[i],
                        tail_prefix + ("└─" if last else "├─"),
                        tail_prefix + ("  " if last else "│ "),
                        node,
                        i,
                        level + 1,
                    )
                )

    root = g.node(root_id) if root_id is not None else g.prime
    if root is not None:
        parents = g.parents(root) if root_id is not None else []
        parent = parents[0] if parents else None
        index = next((i for i, child in enumerate(g.children(parent)) if child is root), 0) if parent else 0
        visit(root, parent, index)
    if root_id is None:
        # A depth limit hides descendants, it does not make them unreachable.
        reachable = set(g.reachable()) if depth is not None else printed
        orphans = [n for n in g.nodes if g.nid(n) not in reachable]
        if orphans:
            lines.append("-- unreachable from root --")
            for n in orphans:
                if g.nid(n) in printed or g.parents(n):
                    continue
                visit(n, None, 0)
            for n in orphans:
                if g.nid(n) not in printed and depth is None:
                    visit(n, None, 0)
    return lines


def state_list(
    g: Graph,
    r: Renderer,
    only: Optional[str] = None,
    expand: Optional[Callable[[dict], Optional[List[str]]]] = None,
    hide_ids: bool = False,
) -> List[str]:
    """FSM view: every state with its outgoing transitions in evaluation order."""
    lines: List[str] = []
    start = g.prime
    if start is not None and only is None:
        lines.append(f"start → #{'0'} {start.get('_name') or ''}".rstrip())
    nodes = [g.node(only)] if only is not None else g.nodes
    for n in nodes:
        display = "" if hide_ids else g.nid(n)
        lines.append(f"#{display} {_with_pos(r.node_label(n), r, n)}")
        if expand is not None:
            for s in expand(n) or []:
                lines.append(f"   ┆ {s}")
        for c in g.out.get(g.nid(n), []):
            dst = g.by_id.get(target_id(c))
            cond = r.task(c.get("_condition")) if c.get("_condition") else "(always)"
            off = "[off] " if c.get("_isDisabled") else ""
            mode = c.get("_transitionCallMode")
            mode_s = f" mode={r.literal(mode, 'FSM.TransitionCallMode')}" if mode else ""
            dname = (dst.get("_name") or "") if dst else "?"
            lines.append(f"   {off}--[{cond}]--> #{target_id(c)}{' ' + dname if dname else ''}{mode_s}")
    return lines


def dialogue(g: Graph, r: Renderer, only: Optional[str] = None, hide_ids: bool = False) -> List[str]:
    """Dialogue view: one block per node with actor, text, choices and next nodes."""
    lines: List[str] = []
    nodes = [g.node(only)] if only is not None else g.nodes
    if g.prime is not None and only is None:
        lines.append(f"start → #{'0'}")
    for n in nodes:
        display = "" if hide_ids else g.nid(n)
        t = simple_name(fsjson.type_name(n))
        actor = n.get("_actorName")
        who = (
            f"[{actor}] "
            if actor and t in ("StatementNode", "MultipleChoiceNode", "ActionNode", "ConditionNode")
            else ""
        )
        if t == "StatementNode":
            st = n.get("statement") or {}
            lines.append(f"#{display} {who}Say {_quote(st.get('_text', ''))}" + _meta(st) + r.at(n))
        elif t == "MultipleChoiceNode":
            lines.append(
                f"#{display} {who}Choice"
                + (f" [time={n['availableTime']}]" if n.get("availableTime") else "")
                + r.at(n)
            )
        elif t == "Jumper":
            uid = jump_target(n)
            dst = next((g.nid(x) for x in g.nodes if uid and x.get(NODE_UID) == uid), None)
            lines.append(f"#{display} Jump → " + (f"#{dst}" if dst is not None else f"<missing {uid}>") + r.at(n))
        else:
            lines.append(f"#{display} {who}{_with_pos(r.node_label(n), r, n)}")
        if t == "MultipleChoiceNode":
            kids = g.out.get(g.nid(n), [])
            for i, ch in enumerate(n.get("availableChoices") or []):
                st = ch.get("statement") or {}
                cond = f" if {r.task(ch['condition'])}" if ch.get("condition") else ""
                dst = target_id(kids[i]) if i < len(kids) else "∅"
                lines.append(f"   {i + 1}) {_quote(st.get('_text', ''))}{cond} → #{dst}")
            continue
        if t == "Jumper":
            continue
        for i, c in enumerate(g.out.get(g.nid(n), [])):
            label = ""
            if t == "ConditionNode":
                label = "true " if i == 0 else "false "
            elif t == "MultipleConditionNode":
                conds = n.get("conditions") or []
                label = f"if {r.task(conds[i])} " if i < len(conds) else "else "
            off = "[off] " if c.get("_isDisabled") else ""
            lines.append(f"   {off}{label}→ #{target_id(c)}")
    return lines


def _with_pos(label: str, r: Renderer, node: dict) -> str:
    at = r.at(node)
    if at and " // " in label:
        head, comment = label.split(" // ", 1)
        return f"{head}{at} // {comment}"
    return label + at


def _quote(text: str) -> str:
    t = (text or "").replace("\n", "\\n")
    return f'"{t[:200]}{"…" if len(t) > 200 else ""}"'


def _meta(st: dict) -> str:
    return f" meta={st['_meta']}" if st.get("_meta") else ""


def render_graph(
    g: Graph,
    r: Renderer,
    node: Optional[str] = None,
    depth: Optional[int] = None,
    expand=None,
    with_header: bool = True,
    hide_ids: bool = False,
) -> List[str]:
    """Hide only node labels for diffs. Indices on edges and numbers in user text carry meaning."""
    lines = header(g, r) if with_header else []
    if g.kind == "fsm":
        lines += state_list(g, r, node, expand, hide_ids)
    elif g.kind == "dt":
        lines += dialogue(g, r, node, hide_ids)
    else:
        lines += tree(g, r, node, depth, expand, hide_ids)
    return lines


def change_view(ws, graph: Graph) -> List[str]:
    """Compact lines for cross-asset diffs, including variable and actor declarations."""
    return render_graph(graph, ws.renderer(graph), hide_ids=True)[1:]
