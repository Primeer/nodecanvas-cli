"""Checks for overrides of exposed variables on a GraphOwner."""

from __future__ import annotations

from typing import List, Tuple

from . import fsjson
from .model import Graph
from .schema import bare_name, generic_args
from .serialized import alias_generic
from .views import var_type


def exposed_issues(ws, g: Graph) -> List[Tuple[str, str, str, str]]:
    """``(at, severity, code, message)`` for owner overrides of this graph's exposed variables."""

    out = []
    for o in ws.owners.owners_of(g):
        at = f"owner {o.address}"
        for ex in o.exposed:
            v = g.var_by_id(ex.var_id)
            if v is None:
                out.append(
                    (
                        at,
                        "warning",
                        "exposed-override-stale",
                        f"overrides variable {ex.var_id[:8]}, which is not on the graph's blackboard",
                    )
                )
                continue
            vt = generic_args(fsjson.type_name(v))
            if ex.value_type and vt and bare_name(ex.value_type) != bare_name(vt[0]):
                shown, actual = alias_generic(ws.schema.display(ex.value_type)), var_type(v, ws.schema)
                if shown == actual:
                    shown, actual = bare_name(ex.value_type), bare_name(vt[0])
                out.append(
                    (
                        at,
                        "warning",
                        "exposed-override-type",
                        f"${v.get('_name')} is overridden as {shown}, the variable is {actual}",
                    )
                )
    return out
