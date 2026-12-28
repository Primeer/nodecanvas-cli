"""Shared command parsing and dispatch for the terminal and MCP adapters."""

from __future__ import annotations

import argparse
import difflib
import json
import subprocess
import sys
from pathlib import Path
from typing import Callable, List, Optional

from . import (
    __version__,
    assets,
    dialogue,
    discover,
    explain,
    lint,
    ops,
    owner_views,
    refactor,
    refs,
    scaffold,
    unity_sizes,
    verify,
)
from .bindings import lost_bindings_by_member
from .container import UnityFile
from .errors import NodeCanvasCliError
from .model import Graph
from .owner_views import exposed_value
from .owners import external_vars
from .refs import variable_usage
from .serialized import VALUE, VARIABLE_ID, connection_data, target_id
from .spec import Speccer
from .views import header, render_graph, var_type
from .workspace import Workspace


def _out(lines: List[str]) -> None:
    sys.stdout.write("\n".join(lines) + ("\n" if lines else ""))


def cmd_list(ws: Workspace, a) -> int:
    rows = []
    for g in ws.all_graphs():
        if a.kind and g.kind != a.kind:
            continue
        subs = [ws.ref_display(ref) for n in g.nodes if (ref := g.subgraph_ref(n)) is not None and not ref.is_null]
        rows.append((g, sorted(set(subs))))
    if a.json:
        print(
            json.dumps(
                [
                    {
                        "name": g.name,
                        "address": g.loaded.slot.address,
                        "kind": g.kind,
                        "nodes": len(g.nodes),
                        "subgraphs": s,
                    }
                    for g, s in rows
                ],
                ensure_ascii=False,
                indent=1,
            )
        )
        return 0
    for g, subs in rows:
        line = f"{g.kind:<4} {len(g.nodes):>4}  {g.loaded.slot.address}"
        if subs and not a.brief:
            line += "  uses: " + ", ".join(subs)
        print(line)
    return 0


def cmd_show(ws: Workspace, a) -> int:
    g = ws.graph(a.graph, a.kind)
    active = set()

    def render(current: Graph, level: int) -> List[str]:
        def expand(node: dict) -> Optional[List[str]]:
            if level >= a.expand_depth:
                return None
            ref = current.subgraph_ref(node)
            sub = ws.ref_graph(ref) if ref is not None else None
            if sub is None or sub.loaded.slot.address in active:
                return None
            return render(sub, level + 1)

        active.add(current.loaded.slot.address)
        try:
            ext = external_vars(ws, current)
            r = ws.renderer(current, ext)
            r.positions = a.positions
            lines = render_graph(
                current,
                r,
                a.node if level == 0 else None,
                a.depth if level == 0 else None,
                expand if a.expand else None,
            )
            if ext:
                at = len(header(current, r))
                lines.insert(at, "external: " + "  ".join(f"${e.name}({EXT_KIND[e.kind]})" for e in ext))
            return lines
        finally:
            active.remove(current.loaded.slot.address)

    lines = render(g, 0)
    _out(lines)
    return 0


EXT_KIND = {"global": "global", "owner": "owner", "missing-global": "missing", "missing": "missing"}


def cmd_node(ws: Workspace, a) -> int:
    g = ws.graph(a.graph, a.kind)
    if a.raw:
        out = {}
        for nid in a.ids:
            n = g.node(nid)
            out[g.nid(n)] = {"node": n, "out": [c for c in g.out.get(g.nid(n), [])]}
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0

    sp = Speccer(ws, g)
    for nid in a.ids:
        n = g.node(nid)
        print(f"#{g.nid(n)} " + json.dumps(sp.node(n), ensure_ascii=False))
        outs = []
        for c in g.out.get(g.nid(n), []):
            extra = connection_data(c)
            label = f"#{target_id(c)}" + (" [off]" if extra.pop("_isDisabled", False) else "")
            if "_condition" in extra:
                label += " if " + json.dumps(sp.task(extra.pop("_condition")), ensure_ascii=False)
            if extra:
                label += " " + json.dumps(extra, ensure_ascii=False)
            outs.append(label)
        if outs:
            print("   → " + ", ".join(outs))
    return 0


def cmd_vars(ws: Workspace, a) -> int:
    g = ws.graph(a.graph, a.kind)
    usage = variable_usage(g)
    r = ws.renderer(g)

    for name, v in g.variables.items():
        t = var_type(v, ws.schema)
        if t == "VariableSeperator":
            print(f"-- {name} --")
            continue
        val = ""
        if VALUE in v:
            val = " = " + r.literal(v[VALUE], t)
        used = usage.get(v.get(VARIABLE_ID, ""), [])
        flags = "pub " if v.get("_isPublic") else ""
        print(f"${name}: {t}{val}  {flags}id={v.get(VARIABLE_ID, '?')[:8]}  used: {' '.join(used) if used else '-'}")

    ext = external_vars(ws, g)
    if ext:
        print("-- referenced, not on this blackboard --")
        for e in ext:
            if e.kind in ("global", "owner"):
                t = var_type(e.var, ws.schema) if e.var else "?"
                src = f"{e.kind}: {e.where}"
            else:
                t, src = "?", "MISSING" + (f" ({e.where})" if e.where else "")
            print(f"${e.name}: {t}  {src}  used: {' '.join(e.users)}")
    for o in ws.owners.owners_of(g):
        for ex in o.exposed:
            var = g.var_by_id(ex.var_id)
            if var is not None:
                print(f"${var.get('_name')} overridden by {o.address} = {exposed_value(ws, ws.owners, o, ex)}")
    return 0


def cmd_diff(ws: Workspace, a) -> int:
    if a.rev.startswith("-"):
        print(f"error: {a.rev!r} is not a revision", file=sys.stderr)
        return 1
    g = ws.graph(a.graph, a.kind)
    slot = g.loaded.slot
    try:
        data = subprocess.run(
            ["git", "show", f"{a.rev}:./{slot.path}"], cwd=ws.project.root, capture_output=True, check=True
        ).stdout
    except FileNotFoundError:
        print("error: git is not available", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as e:
        print(f"error: git show {a.rev}:{slot.path}: {e.stderr.decode(errors='replace').strip()}", file=sys.stderr)
        return 1
    old_file = UnityFile(ws.project.abs(slot.path), slot.path, data)
    match = [s for s in old_file.slots() if s.graph_key == slot.graph_key and s.anchor == slot.anchor]
    if not match:
        print(f"error: {slot.address} does not exist at {a.rev}", file=sys.stderr)
        return 1
    old = Graph(old_file.load(match[0]))

    def lines(graph):
        r = ws.renderer(graph)
        r.positions = a.positions
        return render_graph(graph, r, hide_ids=not a.keep_ids)

    diff = list(difflib.unified_diff(lines(old), lines(g), f"{a.rev}", "working tree", n=a.context, lineterm=""))
    print("\n".join(diff) if diff else "(no changes)")

    for line in lost_bindings_by_member(old, g):
        print(f"warning: lost binding: {line}")
    return 0


def build_parser(*extensions: Callable) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nodecanvas-cli", description="Inspect and edit NodeCanvas graphs in a Unity project."
    )
    p.add_argument("--version", action="version", version=f"nodecanvas-cli {__version__}")
    p.add_argument("--project", type=Path, help="Unity project root (default: search upwards from cwd)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("list", help="list graphs in the project")
    s.add_argument("--kind", choices=["bt", "fsm", "dt"])
    s.add_argument("--brief", action="store_true", help="omit subgraph usage")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("show", help="print a graph in compact notation")
    s.add_argument("graph")
    s.add_argument("--node", help="start from this node id")
    s.add_argument("--depth", type=int, help="limit tree depth (BT)")
    s.add_argument("--expand", action="store_true", help="inline nested graphs")
    s.add_argument("--expand-depth", type=int, default=3)
    s.add_argument("--positions", action="store_true", help="append editor coordinates @(x,y) to every node")
    s.add_argument("--kind", choices=["bt", "fsm", "dt"], help="pick the graph of this kind when the name is ambiguous")
    s.set_defaults(func=cmd_show)

    s = sub.add_parser(
        "node", help="print nodes in the spec form `apply` accepts (or raw JSON) with outgoing connections"
    )
    s.add_argument("graph")
    s.add_argument("ids", nargs="+")
    s.add_argument("--raw", action="store_true", help="print the serialized JSON instead of the spec")
    s.add_argument("--kind", choices=["bt", "fsm", "dt"], help="pick the graph of this kind when the name is ambiguous")
    s.set_defaults(func=cmd_node)

    s = sub.add_parser("diff", help="compare a graph's compact view with a git revision")
    s.add_argument("graph")
    s.add_argument("--rev", default="HEAD", help="git revision to compare against (default: HEAD)")
    s.add_argument("--keep-ids", action="store_true", help="keep node ids (they shift when nodes are added or removed)")
    s.add_argument("--positions", action="store_true", help="include editor coordinates, so layout changes show up")
    s.add_argument("-U", "--context", type=int, default=2)
    s.add_argument("--kind", choices=["bt", "fsm", "dt"], help="pick the graph of this kind when the name is ambiguous")
    s.set_defaults(func=cmd_diff)

    s = sub.add_parser("vars", help="print the blackboard and where each variable is used")
    s.add_argument("graph")
    s.add_argument("--kind", choices=["bt", "fsm", "dt"], help="pick the graph of this kind when the name is ambiguous")
    s.set_defaults(func=cmd_vars)

    for module in (
        refs,
        lint,
        ops,
        discover,
        refactor,
        assets,
        owner_views,
        scaffold,
        explain,
        dialogue,
        verify,
        unity_sizes,
    ):
        module.register(sub)
    for register in extensions:
        register(sub)
    return p


def execute(args: argparse.Namespace) -> int:
    ws = None
    try:
        ws = Workspace(args.project)
        return args.func(ws, args) or 0
    except (NodeCanvasCliError, OSError, UnicodeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1 if ws is not None else 2
    finally:
        if ws is not None:
            for address, problem in ws.problems.items():
                print(f"warning: skipped {address}: {problem.message}", file=sys.stderr)
            ws.close()
