"""Reverse lookups across all graphs: members, subgraphs, variables, task/node types."""

from __future__ import annotations

import json
from typing import Dict, List

from .assetrefs import refs_to
from .model import Graph, walk
from .refindex import matches_asset, search
from .serialized import TARGET_VARIABLE_ID


def variable_usage(g: Graph) -> Dict[str, List[str]]:
    """Map variable id -> list of ``#node`` / ``#a->#b`` labels that reference it."""
    out: Dict[str, List[str]] = {}
    for owner in list(g.nodes) + list(g.connections):
        label = g.owner_label(owner)
        for _, d in walk(owner):
            vid = d.get(TARGET_VARIABLE_ID)
            if vid:
                lst = out.setdefault(vid, [])
                if label not in lst:
                    lst.append(label)
    return out


def find_refs(ws, query: str, kind: str = "auto"):
    """Yield (graph, label, what) for callers which need the matching Graph instances."""
    for hit in search(ws, query, kind, describe=False):
        yield ws.load(hit.slot), hit.label, hit.what


def _asset_hits(ws, query: str) -> list:
    """References to the graph named by query from fields of other assets."""
    low = query.strip().lower()
    return [r for s in ws.slots if not s.bound and matches_asset(s.path, low) for r in refs_to(ws, s.path)]


def cmd_refs(ws, a) -> int:
    hits = list(search(ws, a.query, a.kind, describe=not a.json))
    assets = _asset_hits(ws, a.query) if a.kind in ("auto", "graph") else []
    if a.json:
        print(
            json.dumps(
                [{"graph": h.slot.address, "at": h.label, "what": h.what} for h in hits]
                + [{"asset": r.path, "at": r.obj, "what": f"field {r.field}"} for r in assets],
                ensure_ascii=False,
                indent=1,
            )
        )
        return 0
    if not hits and not assets:
        print(f"no references to {a.query!r}")
        return 0
    cur = None
    for h in hits:
        if h.slot.address != cur:
            cur = h.slot.address
            print(cur)
        print(f"  {h.label:<10} {h.what:<28} {h.detail}")
    for r in assets:
        print(f"referenced by: {r.label}")
    return 0


def register(sub) -> None:
    s = sub.add_parser("refs", help="find where a method/property, subgraph, variable or type is used")
    s.add_argument("query", help="Type.member, member, subgraph name, $variable or task/node type")
    s.add_argument("--kind", choices=["auto", "member", "graph", "var", "type"], default="auto")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_refs)
