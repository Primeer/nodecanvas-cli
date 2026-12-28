"""CLI views of graph owners, prefab instances, and blackboards."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Dict, List, Optional

from . import fsjson
from .assetrefs import refs_to
from .container import ObjectRef, reference_at
from .model import Graph
from .owners import BB, Exposed, Index, Owner
from .render import Renderer
from .schema import short_generic
from .serialized import VALUE, VARIABLE_ID, alias_generic
from .views import var_type


def _shown(t: Optional[str], schema) -> str:
    return alias_generic(schema.display(t)) if t else "?"


# ---------------------------------------------------------------------------- rendering


@dataclass
class _ComponentValues:
    refs: List[ObjectRef]
    bb: Optional[BB] = None

    def var_by_id(self, vid: str) -> Optional[dict]:
        return self.bb.var(vid, None) if self.bb else None

    def ref(self, index) -> Optional[ObjectRef]:
        return reference_at(self.refs, index)


def _renderer(ws, idx: Index, path: str, refs: List[ObjectRef], bb: Optional[BB] = None) -> Renderer:
    def resolve(ref: ObjectRef) -> str:
        return ws.ref_display(ref) if ref.guid else idx.local_name(path, ref.file_id)

    return Renderer(_ComponentValues(refs, bb), ws.schema, resolve)


def var_lines(ws, bb: BB, indent: str = "  ") -> List[str]:
    shared = _renderer(ws, ws.owners, bb.path, bb.refs, bb)
    out = []
    for name, v in bb.variables.items():
        t = var_type(v, ws.schema)
        if t == "VariableSeperator":
            out.append(f"{indent}-- {name} --")
            continue
        table = bb.variable_refs.get(name)
        r = _renderer(ws, ws.owners, bb.path, table, bb) if table is not None else shared
        val = " = " + r.literal(v[VALUE], t) if VALUE in v else ""
        out.append(f"{indent}${v.get('_name', name)}: {t}{val}")
    return out


def exposed_value(ws, idx: Index, o: Owner, ex: Exposed) -> str:
    if VALUE not in ex.data:
        return "default"
    return _renderer(ws, idx, o.path, ex.refs).literal(ex.data[VALUE], _shown(ex.value_type, ws.schema))


def _graph_label(ws, ref: Optional[ObjectRef]) -> str:
    return ws.ref_display(ref) if ref is not None else "none"


def describe_owner(ws, idx: Index, o: Owner, g: Optional[Graph]) -> List[str]:
    bbs = idx.owner_blackboards(o)
    head = f"{o.address}  {o.cls}"
    if o.bound:
        head += "  (bound graph)"
    if bbs:
        parts = []
        for b in bbs:
            names = ", ".join("$" + v.get("_name", k) for k, v in b.variables.items()) or "no variables"
            parts.append(f"{b.cls} {b.address if b.role == 'asset' else ''}".strip() + f": {names}")
        head += "  bb: " + "; parent ".join(parts)
    elif o.blackboard is not None:
        head += "  bb: <not found>"
    lines = [head]
    for ex in o.exposed:
        v = g.var_by_id(ex.var_id) if g is not None else None
        name = "$" + v.get("_name", "?") if v is not None else f"${ex.var_id[:8]}!"
        lines.append(f"  {name} = {exposed_value(ws, idx, o, ex)}  ({_shown(ex.value_type, ws.schema)})")
    return lines


def subgraph_parents(ws) -> Dict[str, List[str]]:
    """``asset path -> ["Parent #node", ...]`` for graphs used as subgraphs / nested graphs."""
    out: Dict[str, List[str]] = {}
    for link in ws.subgraph_links():
        out.setdefault(link.path, []).append(f"{link.parent.name} #{link.parent.nid(link.node)}")
    return out


def cmd_owners(ws, a) -> int:
    idx = ws.owners
    if a.all or not a.graph:
        return _owners_all(ws, idx, a)
    g = ws.graph(a.graph, a.kind)
    owners = idx.owners_of(g)
    parents = subgraph_parents(ws).get(g.loaded.slot.path, []) if not g.loaded.slot.bound else []
    insts = idx.instances_of(g) if not g.loaded.slot.bound else []
    assets = refs_to(ws, g.loaded.slot.path) if not g.loaded.slot.bound else []
    if a.json:
        print(
            json.dumps(
                {
                    "graph": g.loaded.slot.address,
                    "owners": [_owner_json(ws, idx, o, g) for o in owners],
                    "prefab_instances": [{"file": i.path, "source": _graph_label(ws, i.source)} for i in insts],
                    "subgraph_of": parents,
                    "referenced_by": [{"file": r.path, "object": r.obj, "field": r.field} for r in assets],
                },
                ensure_ascii=False,
                indent=1,
            )
        )
        return 0
    print(f"{g.name}  {g.loaded.slot.address}")
    for o in owners:
        for line in describe_owner(ws, idx, o, g):
            print("  " + line)
    for i in insts:
        print(
            f"  {i.path}  PrefabInstance of {_graph_label(ws, i.source)} overrides _graph "
            "(via PrefabInstance, not parsed further)"
        )
    if parents:
        print("  subgraph of: " + ", ".join(parents))
    for r in assets:
        print(f"  referenced by: {r.label}")
    if not owners and not insts and not parents and not assets:
        print("  not assigned to any owner or parent graph, and no asset references it (may be assigned from code)")
    return 0


def _owner_json(ws, idx, o: Owner, g: Optional[Graph]) -> dict:
    out: dict = {
        "at": o.address,
        "class": o.cls,
        "bound": o.bound,
        "graph": _graph_label(ws, o.graph) if o.graph else None,
        "blackboards": [
            {"at": b.address, "class": b.cls, "variables": list(b.variables)} for b in idx.owner_blackboards(o)
        ],
        "exposed": [],
    }
    for ex in o.exposed:
        v = g.var_by_id(ex.var_id) if g is not None else None
        out["exposed"].append(
            {
                "variable": v.get("_name") if v is not None else None,
                "id": ex.var_id,
                "type": _shown(ex.value_type, ws.schema),
                "value": exposed_value(ws, idx, o, ex),
            }
        )
    return out


def _owners_all(ws, idx: Index, a) -> int:
    parents = subgraph_parents(ws)
    rows = []
    for g in ws.all_graphs():
        if a.kind and g.kind != a.kind:
            continue
        owners = idx.owners_of(g)
        subs = parents.get(g.loaded.slot.path, []) if not g.loaded.slot.bound else []
        insts = idx.instances_of(g) if not g.loaded.slot.bound else []
        assets = refs_to(ws, g.loaded.slot.path) if not g.loaded.slot.bound else []
        rows.append((g, owners, subs, insts, assets))
    unassigned = [o for o in idx.owners if o.graph is None and not o.bound]
    orphan_owners = [o for o in unassigned if o.address not in ws.config.runtime_owners]
    runtime_owners = [o for o in unassigned if o.address in ws.config.runtime_owners]
    if a.json:
        print(
            json.dumps(
                {
                    "graphs": [
                        {
                            "graph": g.loaded.slot.address,
                            "kind": g.kind,
                            "owners": [f"{o.address} ({o.cls})" for o in owners],
                            "prefab_instances": [i.path for i in insts],
                            "subgraph_of": subs,
                            "referenced_by": [{"file": r.path, "object": r.obj, "field": r.field} for r in assets],
                            "unassigned": not (owners or subs or insts or assets),
                        }
                        for g, owners, subs, insts, assets in rows
                    ],
                    "owners_without_graph": [f"{o.address} ({o.cls})" for o in orphan_owners],
                    "owners_assigned_at_runtime": [f"{o.address} ({o.cls})" for o in runtime_owners],
                },
                ensure_ascii=False,
                indent=1,
            )
        )
        return 0
    width = max([len(g.name) for g, *_ in rows] + [10])
    for g, owners, subs, insts, assets in rows:
        parts = [f"{o.address} ({o.cls})" for o in owners if not o.bound]
        parts += [f"bound to {o.go or o.address} ({o.cls})" for o in owners if o.bound]
        parts += [f"{i.path} (PrefabInstance override)" for i in insts]
        if subs:
            parts.append("subgraph of " + ", ".join(subs))
        if assets:
            parts.append("referenced by " + ", ".join(r.label for r in assets))
        print(
            f"{g.name:<{width}}  " + ("; ".join(parts) if parts else "— not assigned in assets (may be set from code)")
        )
    for o in orphan_owners:
        print(f"{'(no graph)':<{width}}  {o.address} ({o.cls}) has no graph assigned")
    for o in runtime_owners:
        print(f"{'(runtime)':<{width}}  {o.address} ({o.cls}) is configured for runtime assignment")
    return 0


def cmd_blackboards(ws, a) -> int:
    idx = ws.owners
    bbs = [b for b in idx.blackboards if not a.globals or b.role in ("global", "asset")]
    if a.json:
        print(
            json.dumps(
                [
                    {
                        "at": b.address,
                        "kind": b.role,
                        "class": b.cls,
                        "identifier": b.identifier,
                        "parent": _graph_label(ws, b.parent) if b.parent else None,
                        "variables": {
                            v.get("_name", k): {"type": short_generic(fsjson.type_name(v)), "id": v.get(VARIABLE_ID)}
                            for k, v in b.variables.items()
                        },
                    }
                    for b in bbs
                ],
                ensure_ascii=False,
                indent=1,
            )
        )
        return 0
    if not bbs:
        print("no blackboards found")
        return 0
    for b in bbs:
        extra = f'  identifier="{b.identifier}"' if b.role == "global" else ""
        if b.parent is not None:
            pb = idx.bb_at(b.parent, b.path)
            extra += f"  parent={pb.address if pb else _graph_label(ws, b.parent)}"
        print(f"{b.address}  {b.cls}{extra}")
        lines = var_lines(ws, b)
        print("\n".join(lines) if lines else "  (no variables)")
    return 0


def register(sub) -> None:
    s = sub.add_parser("owners", help="where a graph runs: GraphOwners (prefabs/scenes) and parent graphs")
    s.add_argument("graph", nargs="?", help="graph to look up (omit or --all for a table of every graph)")
    s.add_argument("--all", action="store_true", help="table graph → owners; flags graphs assigned nowhere")
    s.add_argument("--kind", choices=["bt", "fsm", "dt"])
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_owners)

    s = sub.add_parser(
        "blackboards", help="Blackboard / GlobalBlackboard components and AssetBlackboards with their variables"
    )
    s.add_argument("--global", dest="globals", action="store_true", help="only global and asset blackboards")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_blackboards)
