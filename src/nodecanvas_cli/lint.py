"""Static checks over graphs: missing types, dangling variables, broken reflection bindings,
broken subgraph links, structural arity, unreachable nodes."""

from __future__ import annotations

import json
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

from . import fsjson
from . import owners as owners_mod
from .bindings import check_task, is_reference_type, operation_target
from .builtin import UNITY_BASE_MEMBERS
from .container import value_of
from .model import Graph, walk
from .nodesize import workspace_sizes
from .owner_checks import exposed_issues
from .owners import overridden_ids
from .refs import variable_usage
from .schema import bare_name, short_generic, simple_name, variable_value_type
from .serialized import (
    NESTED_KEYS,
    SUBGRAPH_FIELDS,
    SUBGRAPH_VARIABLE_ID,
    TARGET_VARIABLE_ID,
    VALUE,
    VARIABLE_ID,
    VARIABLE_MAP,
    is_connection,
)
from .typedwalk import bound_params, is_write_field, stale_refs, used_variables
from .typerel import (
    ERROR,
    INFO,
    REASONS,
    STORED_TYPE_REASONS,
    WARNING,
    Rel,
    relation,
    severity,
    stored_type_severity,
)
from .views import var_type as shown_type

_LEVELS = {INFO: 0, WARNING: 1, ERROR: 2}
_SKIP_TYPE_PREFIXES = ("System.", "UnityEngine.", "Unity.")


@dataclass
class Issue:
    graph: str
    at: str
    severity: str
    code: str
    message: str
    fix: Optional[dict] = None

    def line(self) -> str:
        text = f"{self.severity:<7} {self.at:<10} {self.code:<20} {self.message}"
        if self.fix is not None:
            text += "\n          fix: " + json.dumps(self.fix, ensure_ascii=False)
        return text


def introduced_issues(before: Iterable[Issue], after: Iterable[Issue]) -> Iterable[Issue]:
    """Node numbers can change on save. Compare diagnostics by content, retaining multiplicity."""

    def signature(issue: Issue):
        return issue.graph, issue.severity, issue.code, issue.message

    remaining = Counter(signature(i) for i in before)
    for issue in after:
        key = signature(issue)
        if remaining[key] > 0:
            remaining[key] -= 1
        else:
            yield issue


def _renamed_text(renamed) -> str:
    """``[(saved name, candidates)]`` from ``Schema.renamed`` as a phrase."""
    parts = []
    for old, cands in renamed:
        if len(cands) == 1:
            parts.append(f"{old} is now {cands[0].full_name}")
        else:
            names = ", ".join(c.full_name for c in cands[:3]) + (", …" if len(cands) > 3 else "")
            parts.append(f"{old} not found, ambiguous: {len(cands)} types named {cands[0].name} ({names})")
    return "; ".join(parts)


def subgraph_issue(sub: Graph, field: str, *, check_variables: bool) -> Optional[Tuple[str, str]]:
    """Keep the preconditions for a proposed mapping repair and the actual edit identical."""
    expected = SUBGRAPH_FIELDS[field]
    if expected != "Graph" and simple_name(sub.type) != expected:
        return "subgraph-type", f"{sub.name} is a {simple_name(sub.type)}, expected {expected}"
    if check_variables:
        for problem in sub.variable_issues():
            return "invalid-variable", f"cannot check mappings to {sub.name}: {problem}"
    return None


def lint_graph(ws, g: Graph) -> List[Issue]:
    issues: List[Issue] = []
    name = g.loaded.slot.address
    schema = ws.schema

    def add(at, sev, code, msg, fix=None):
        issues.append(Issue(name, at, sev, code, msg, fix))

    nc = schema.has_nodecanvas

    cache = {}

    def external():
        if "ext" not in cache:
            cache["ext"] = {e.key: e for e in owners_mod.external_vars(ws, g)}
        return cache["ext"]

    def owned():
        return bool(ws.owners.owners_of(g))

    def missing(at, label, mt, code, not_found):
        renamed = schema.renamed(mt)
        if renamed is None:
            add(at, ERROR, code, not_found)
        elif renamed:
            add(
                at,
                WARNING,
                "stale-type-name",
                f"{label}: saved as missing {short_generic(mt)}; {_renamed_text(renamed)}, "
                "NodeCanvas finds it by short name and restores it on load; "
                "resave in Unity (verify --unity --resave) to store the current name",
            )
        else:
            add(
                at,
                INFO,
                "recoverable-missing",
                f"{label}: saved as missing {short_generic(mt)}, but the type exists; "
                "NodeCanvas restores it on load and drops the wrapper on the next save in the editor",
            )

    for problem in g.variable_issues():
        add("bb", ERROR, "invalid-variable", problem)

    for vname, v in g.variables.items():
        if "MissingVariableType" in fsjson.type_name(v):
            mt = v.get("_missingType", "?")
            missing("bb", f"${vname}", mt, "missing-var-type", f"${vname}: type {short_generic(mt)} not found")

    for k, missing_id in g.invalid_links():
        add("conn", ERROR, "dangling-connection", f"{k} refers to missing node #{missing_id}")

    for owner in list(g.nodes) + list(g.connections):
        at = g.owner_label(owner)
        for path, d in walk(owner):
            t = d.get(fsjson.TYPE)
            if t and "Framework.Internal.Missing" in t:
                mt = d.get("_missingType", "?")
                missing(at, simple_name(t), mt, "missing-type", f"{simple_name(t)}: {short_generic(mt)} not found")
            elif (
                t
                and not t.startswith(_SKIP_TYPE_PREFIXES)
                and not t.startswith("NodeCanvas.Framework.Variable")
                and (nc or not t.startswith(("NodeCanvas.", "ParadoxNotion.")))
                and schema.find(t) is None
            ):
                renamed = schema.renamed(t)
                if renamed:
                    add(
                        at,
                        WARNING,
                        "stale-type-name",
                        f"{short_generic(t)}: {_renamed_text(renamed)}, NodeCanvas finds it by short name on load; "
                        "resave in Unity (verify --unity --resave) to store the current name",
                    )
                else:
                    add(at, WARNING, "unknown-type", f"{short_generic(t)} not found in project sources")
            vid = d.get(TARGET_VARIABLE_ID)
            if vid:
                var = g.var_by_id(vid)
                vn = d.get("_name")
                if var is None:
                    ext = external().get((vid, vn))
                    if vn and "/" not in vn and g.var_by_name(vn) is not None:
                        add(
                            at,
                            WARNING,
                            "var-id-mismatch",
                            f"${vn}: id {vid[:8]} not found, a variable with this name exists",
                        )
                    elif ext is not None and ext.kind == "global":
                        add(at, INFO, "global-var", f"${vn} resolves to the GlobalBlackboard in {ext.where}")
                    elif ext is not None and ext.kind == "missing-global":
                        add(at, WARNING, "missing-global-var", f"${vn}: {ext.where}")
                    elif ext is not None and ext.kind == "owner":
                        add(at, INFO, "owner-var", f"${vn} comes from the owner's blackboard {ext.where}")
                    else:
                        add(
                            at,
                            ERROR,
                            "dangling-var",
                            f"${vn or '?'} ({vid[:8]}) is not on the blackboard"
                            + (" nor on its owners' blackboards" if owned() else ""),
                        )
                elif vn and var.get("_name") != vn:
                    add(at, INFO, "var-renamed", f"${vn} is now named ${var.get('_name')}")
            if isinstance(d.get("method"), dict) and isinstance(d.get("parameters"), list):
                for sev, code, msg, fix in check_task(ws, g, owner, path, d):
                    add(at, sev, code, msg, fix)
            bi = d.get("_baseInfo")
            if isinstance(bi, str) and "|" in bi:
                tname, member = bi.split("|")[0], bi.split("|")[1]
                kinds = schema.member_kinds(tname, member)
                if kinds is not None and not kinds:
                    bare = member[4:] if member.startswith(("get_", "set_")) else member
                    complete = schema.chain_is_complete(tname) or (
                        schema.chain_ends_in_unity(tname) and bare not in UNITY_BASE_MEMBERS
                    )
                    add(
                        at,
                        ERROR if complete else WARNING,
                        "missing-member",
                        f"{simple_name(tname)}.{member} not found in sources"
                        + ("" if complete else " (type has bases outside the project sources)"),
                    )
        if is_connection(owner):
            continue
        for k in NESTED_KEYS:
            p = owner.get(k)
            if not isinstance(p, dict):
                continue
            if VALUE in p:
                ref = g.subgraph_ref(owner, k)
                if ref is None and p[VALUE] not in (0, None):
                    add(at, ERROR, "missing-subgraph", f"{k} has invalid object reference index {p[VALUE]!r}")
                    continue
                if ref is None or ref.is_null:
                    add(at, WARNING, "empty-subgraph", f"{k} is not assigned")
                    continue
                sub = ws.ref_graph(ref)
                if sub is None and ref.guid:
                    add(at, ERROR, "missing-subgraph", f"{k} cannot resolve fileID {ref.file_id} (guid {ref.guid})")
                    continue
                if sub is not None:
                    mappings = owner.get(VARIABLE_MAP) or []
                    link_issue = subgraph_issue(sub, k, check_variables=bool(mappings))
                    if link_issue:
                        add(at, ERROR, *link_issue)
                        continue
                    if not mappings:
                        continue
                    ids = {v.get(VARIABLE_ID) for v in sub.variables.values()}
                    for sid in dict.fromkeys(m.get(SUBGRAPH_VARIABLE_ID) for m in mappings):
                        if sid and sid not in ids:
                            fix = dict(operation_target(g, owner), op="prune-mapping", variableId=sid)
                            add(
                                at, WARNING, "stale-mapping", f"mapping to {sid[:8]} has no variable in {sub.name}", fix
                            )
            elif not (p.get("_name") or p.get(TARGET_VARIABLE_ID)):
                add(at, WARNING, "empty-subgraph", f"{k} is not assigned")

    # FSM event nodes (including AnyState) run independently of the active state.
    entries = (n for n in g.nodes if g.kind == "fsm" and schema.connection_limits(fsjson.type_name(n))[0] == 0)
    reach = set(g.reachable(entries))
    for node in g.nodes:
        nid = g.nid(node)
        t = fsjson.type_name(node)
        at = f"#{nid}"
        kids = g.out.get(nid, [])
        parents = g.inc.get(nid, [])
        max_in, max_out = schema.connection_limits(t)
        role = schema.role(t)
        if max_out is not None and max_out >= 0 and len(kids) > max_out:
            add(at, ERROR, "too-many-children", f"{simple_name(t)} allows {max_out} outgoing, has {len(kids)}")
        if max_in is not None and max_in >= 0 and len(parents) > max_in:
            add(at, ERROR, "too-many-parents", f"{simple_name(t)} allows {max_in} incoming, has {len(parents)}")
        if g.kind == "bt":
            if simple_name(t) == "Merge" and len(parents) <= 1:
                add(at, INFO, "redundant-merge", 'Merge with a single parent can be removed (apply {"op": "simplify"})')
            if role == "decorator" and not kids:
                add(at, INFO, "empty-decorator", f"{simple_name(t)} has no child")
            if role == "composite" and not kids:
                add(at, WARNING, "empty-composite", f"{simple_name(t)} has no children")
        if nid not in reach and max_in != 0:
            add(at, WARNING, "unreachable", f"{simple_name(t)} is not reachable from the start node")
        for fname, f in schema.fields(t).items():
            if any(a.endswith("AutoSortWithChildrenConnections") for a in f.attrs):
                lst = node.get(fname)
                # a MultipleChoiceNode may have choices not linked yet (dt lint: choice-unlinked)
                spare_ok = simple_name(t) == "MultipleChoiceNode" and len(lst or []) > len(kids)
                if isinstance(lst, list) and len(lst) != len(kids) and not spare_ok:
                    add(at, ERROR, "child-list-mismatch", f"{fname} has {len(lst)} entries for {len(kids)} children")
    for at, sev, code, msg in exposed_issues(ws, g):
        add(at, sev, code, msg)
    issues.extend(_layout_issues(ws, g, name))
    issues.extend(_variable_contracts(ws, g, name))
    issues.extend(_bound_param_issues(ws, g, name, external))
    issues.extend(_stale_object_refs(ws, g, name))
    issues.extend(_asset_name(ws, g, name))
    return issues


def _asset_name(ws, g: Graph, name: str) -> List[Issue]:
    """Unity warns when a main asset's m_Name differs from its file name and shows the m_Name in pickers."""

    slot = g.loaded.slot
    if slot.bound:
        return []
    f = g.loaded.file or ws.file(slot.path)
    m_name = value_of(f.lines, slot.doc_start, slot.doc_end, "m_Name")
    stem = Path(slot.path).stem
    if m_name is None or m_name == stem:
        return []
    return [
        Issue(
            name,
            "asset",
            WARNING,
            "name-mismatch",
            f"m_Name {m_name!r} differs from the file name {stem!r}: Unity warns on import and pickers show "
            f"{m_name!r}; rename the file or fix m_Name",
        )
    ]


def _mapped_by_parents(ws, path: str) -> set:
    """Ids of the variables of the graph at ``path`` that some parent maps."""
    return {
        m.get(SUBGRAPH_VARIABLE_ID)
        for link in ws.subgraph_links()
        if link.path == path
        for m in link.node.get(VARIABLE_MAP) or []
    }


def _stored_type_issue(
    ws, g: Graph, name: str, node: dict, sub: Graph, sname: str, sv: dict, index: int
) -> Optional[Issue]:
    """A mapping keeps the type of the subgraph's variable as of when it was made: `_type` does not follow a later
    change of that type until the node is drawn in the editor, and NodeCanvas converts values to it meanwhile."""

    m = node[VARIABLE_MAP][index]
    stored, actual = m.get("_type"), variable_value_type(sv)
    if not stored or not actual or not (m.get("_canRead") or m.get("_canWrite")):
        return None
    level = stored_type_severity(ws.schema, stored, actual)
    if level is None:
        return None
    shown_stored, shown_actual = ws.schema.display_pair(stored, actual)
    text = (
        f"{sub.name}.${sname}: the mapping stores type {shown_stored}, the variable is {shown_actual}; "
        f"{STORED_TYPE_REASONS[level]}"
    )
    literal = VALUE in m and not (m.get("_name") or m.get(TARGET_VARIABLE_ID))
    if literal:
        return Issue(
            name, f"#{g.nid(node)}", level, "stale-mapping-type", text + "; map it again: the value may not fit"
        )
    fix = dict(operation_target(g, node), op="set", path=f"_variablesMap.{index}._type", raw=True, value=actual)
    return Issue(name, f"#{g.nid(node)}", level, "stale-mapping-type", text, fix)


def _variable_contracts(ws, g: Graph, name: str) -> List[Issue]:
    out: List[Issue] = []
    used = variable_usage(g)
    mapped_by_parents = _mapped_by_parents(ws, g.loaded.slot.path)

    overridden = overridden_ids(ws, g)
    for vname, v in g.variables.items():
        if "VariableSeperator" in fsjson.type_name(v):
            continue
        if (
            v.get(VARIABLE_ID) not in used
            and v.get(VARIABLE_ID) not in mapped_by_parents
            and v.get(VARIABLE_ID) not in overridden
        ):
            out.append(
                Issue(
                    name,
                    "bb",
                    INFO,
                    "unused-var",
                    f"${vname} is not used by any node, parent mapping or owner override",
                )
            )
    for n in g.nodes:
        ref = g.subgraph_ref(n)
        sub = ws.ref_graph(ref) if ref is not None else None
        if sub is None:
            continue

        sub_modes = used_variables(sub, sub.nodes + sub.connections)
        entries = {m.get(SUBGRAPH_VARIABLE_ID): m for m in n.get(VARIABLE_MAP) or []}
        positions = {m.get(SUBGRAPH_VARIABLE_ID): i for i, m in enumerate(n.get(VARIABLE_MAP) or [])}
        for sname, sv in sub.variables.items():
            if not sv.get("_isPublic") or "VariableSeperator" in fsjson.type_name(sv):
                continue
            m = entries.get(sv.get(VARIABLE_ID))
            if m is None:
                # an input the subgraph only reads, with no default value of its own: nobody provides it

                vt = variable_value_type(sv)
                if (
                    sub_modes.get(sv.get(VARIABLE_ID)) == "r"
                    and VALUE not in sv
                    and vt
                    and is_reference_type(ws.schema, vt)
                ):
                    out.append(
                        Issue(
                            name,
                            f"#{g.nid(n)}",
                            INFO,
                            "unmapped-subgraph-var",
                            f"{sub.name}.${sname} ({short_generic(vt)}) is read inside but not mapped, "
                            "so it is null there",
                        )
                    )
                continue
            stale = _stored_type_issue(ws, g, name, n, sub, sname, sv, positions[sv.get(VARIABLE_ID)])
            if stale is not None:
                out.append(stale)
            pv = g.var_by_id(m.get(TARGET_VARIABLE_ID)) if m.get(TARGET_VARIABLE_ID) else None
            issue = _mapping_issue(ws, sub, sname, sv, pv, m) if pv is not None else None
            if issue is not None:
                out.append(Issue(name, f"#{g.nid(n)}", issue[0], "mapping-type-mismatch", issue[1]))
    return out


def _mapping_issue(ws, sub: Graph, sname: str, sv: dict, pv: dict, m: dict) -> Optional[Tuple[str, str]]:
    """The worse direction of one mapping: a value passed in (parent -> subgraph) and one read back."""

    st, pt = variable_value_type(sv), variable_value_type(pv)
    if not st or not pt:
        return None
    flows = []
    if m.get("_canWrite") or not m.get("_canRead"):
        flows.append((pt, st))
    if m.get("_canRead"):
        flows.append((st, pt))
    worst = None
    for src, dst in flows:
        rel = relation(ws.schema, src, dst)
        level = severity(rel, src, dst) or (INFO if rel is Rel.UNKNOWN else None)
        if level is not None and (worst is None or _LEVELS[level] > _LEVELS[worst[0]]):
            worst = (level, rel)
    if worst is None:
        return None
    shown_s, shown_p = shown_type(sv, ws.schema), shown_type(pv, ws.schema)
    if shown_s == shown_p:
        shown_s, shown_p = bare_name(st), bare_name(pt)
    text = f"{sub.name}.${sname} ({shown_s}) is mapped to ${pv.get('_name')} ({shown_p})"
    reason = REASONS.get(worst[1])
    return worst[0], f"{text}: {reason}" if reason else text


def _bound_param_issues(ws, g: Graph, name: str, external) -> List[Issue]:
    """Parameters of tasks and nodes against the variables bound to them, with generic types substituted:
    ``SetVariable<A.Pawn>`` holding a variable of ``B.Pawn``. Reflection arguments are ``check_task``'s."""

    out: List[Issue] = []
    for owner in list(g.nodes) + list(g.connections):
        for p in bound_params(ws, owner):
            if not p.expected or VARIABLE_MAP in p.path or "parameters" in p.path:
                continue
            d = p.param
            var = g.var_by_id(d[TARGET_VARIABLE_ID])
            if var is None:
                ext = external().get((d[TARGET_VARIABLE_ID], d.get("_name")))
                var = ext.var if ext is not None else None
            vt = variable_value_type(var) if var is not None else None
            if var is None or not vt:
                continue
            write = is_write_field(p.field, p.owner_type)
            src, dst = (p.expected, vt) if write else (vt, p.expected)
            rel = relation(ws.schema, src, dst)
            level = severity(rel, src, dst)
            if level is None:
                continue
            shown_e, shown_v = ws.schema.display_pair(p.expected, vt)
            field = next((x for x in reversed(p.path) if isinstance(x, str)), "?")
            where = f"{ws.schema.display(p.owner_type)}.{field}" if p.owner_type else field
            verb = f"stores {shown_e} into" if write else f"expects {shown_e}, bound to"
            out.append(
                Issue(
                    name,
                    g.owner_label(owner),
                    level,
                    "param-type-mismatch",
                    f"{where} {verb} ${var.get('_name')} ({shown_v}): {REASONS[rel]}",
                )
            )
    return out


def _stale_object_refs(ws, g: Graph, name: str) -> List[Issue]:
    return [
        Issue(
            name,
            "refs",
            WARNING,
            "stale-object-ref",
            f"{g.loaded.slot.refs_key}[{i}] points to {ws.ref_display(g.refs[i])}, which nothing in the graph uses; "
            "the asset stays a build dependency (the next nodecanvas-cli or Unity save removes the entry)",
        )
        for i in stale_refs(ws, g)
    ]


# Static checks `verify --unity` reports next to what the Editor says: Unity cannot see these, because the types
# convert (through GetComponent, say) and the result is only wrong at run time.
TYPE_CONTRACTS = {"mapping-type-mismatch", "stale-mapping-type", "param-type-mismatch", "arg-type-mismatch"}


def changed_slots_with_parents(ws, quiet: bool = False) -> list:
    """Graphs changed since HEAD (git) and the direct parents of those: `--changed` for checks across graphs."""
    changed = ws.changed_slots()
    parents = ws.parents_of(changed) if changed else []
    if parents and not quiet:
        print(f"also checking {len(parents)} parent graph(s) of changed subgraphs", file=sys.stderr)
    return changed + parents


def static_issues(ws, g: Graph) -> List[Issue]:
    """Every error of ``lint_graph`` and the warnings about type contracts."""
    return [i for i in lint_graph(ws, g) if i.severity == ERROR or (i.severity == WARNING and i.code in TYPE_CONTRACTS)]


OVERLAP_TOLERANCE = 20.0  # node sizes are estimates: ignore rectangles that only touch


def _layout_issues(ws, g: Graph, name: str) -> List[Issue]:
    out: List[Issue] = []
    grid = ws.config.layout.grid
    pos = {}
    for n in g.nodes:
        p = n.get("_position")
        if isinstance(p, dict):
            pos[g.nid(n)] = (float(p.get("x", 0.0)), float(p.get("y", 0.0)))
    estimated = workspace_sizes(ws, g)
    size = {g.nid(n): estimated[id(n)] for n in g.nodes}
    for nid, (x, y) in pos.items():
        if x % grid or y % grid:
            out.append(
                Issue(name, f"#{nid}", INFO, "off-grid", f"position ({x:g}, {y:g}) is not on the {grid:g} px grid")
            )
    if g.kind == "bt":
        for n in g.nodes:
            kids = [g.nid(k) for k in g.children(n)]
            centres = [pos[k][0] + size[k][0] / 2 for k in kids if k in pos]
            if len(centres) == len(kids) > 1 and centres != sorted(centres):
                out.append(
                    Issue(
                        name,
                        f"#{g.nid(n)}",
                        WARNING,
                        "child-order",
                        "children are not left-to-right in execution order; dragging any of them in the "
                        "editor re-sorts them by the centre x (estimated from the node's size) and changes the order",
                    )
                )
    items = sorted(pos.items(), key=lambda kv: (kv[1][1], kv[1][0]))
    tol = OVERLAP_TOLERANCE
    for i, (a, (ax, ay)) in enumerate(items):
        aw, ah = size[a]
        for b, (bx, by) in items[i + 1 :]:
            if by >= ay + ah - tol:
                break  # sorted by y, so nothing further down can reach this node
            bw, bh = size[b]
            if ax < bx + bw - tol and bx < ax + aw - tol:
                out.append(
                    Issue(
                        name,
                        f"#{a}",
                        WARNING,
                        "overlap",
                        f"overlaps #{b}: the nodes' rectangles intersect (estimated size {aw:g}×{ah:g} and "
                        f"{bw:g}×{bh:g} px)",
                    )
                )
    return out


def cmd_lint(ws, a) -> int:
    if a.changed and a.graphs:
        print("error: name graphs or pass --changed, not both", file=sys.stderr)
        return 2
    if a.changed:
        slots = changed_slots_with_parents(ws, quiet=a.json)
        graphs = [g for g in ws.all_graphs(slots) if a.kind is None or g.kind == a.kind]
        if not graphs and not any(s.address in ws.problems for s in slots):
            print("[]" if a.json else "no changed graphs (git diff HEAD + untracked files)")
            return 0
    elif a.graphs:
        slots = [ws.find(q, a.kind) for q in a.graphs]
        slots = list({s.address: s for s in slots}.values())
        graphs = ws.all_graphs(slots)
    else:
        graphs = [g for g in ws.all_graphs() if a.kind is None or g.kind == a.kind]
    issues: List[Issue] = []
    if not ws.schema.has_nodecanvas:
        issues.append(
            Issue(
                "(project)",
                "-",
                WARNING,
                "no-nodecanvas-src",
                "NodeCanvas sources not found: defaults, enums and arity checks are limited",
            )
        )
    for g in graphs:
        issues.extend(lint_graph(ws, g))
    if not a.graphs and not a.changed:
        for guid, files in sorted(ws.project.guid_conflicts.items()):
            issues.append(
                Issue("(project)", "meta", ERROR, "duplicate-guid", f"{guid} is shared by " + ", ".join(files))
            )
        for o in ws.owners.owners:
            if o.graph is None and not o.bound:
                if o.address in ws.config.runtime_owners:
                    issues.append(
                        Issue(
                            o.address, "owner", INFO, "runtime-graph", f"{o.cls} is configured for runtime assignment"
                        )
                    )
                    continue
                issues.append(
                    Issue(
                        o.address,
                        "owner",
                        WARNING,
                        "owner-missing-graph",
                        f"{o.cls} has no graph assigned and no bound graph",
                    )
                )
    selected = {s.address for s in slots} if a.changed or a.graphs else None
    for address, problem in ws.problems.items():
        if selected is None or address in selected:
            issues.append(Issue(address, "file", ERROR, problem.code, problem.message))
    hidden = {s: sum(1 for i in issues if i.severity == s and _LEVELS[s] < _LEVELS[a.min]) for s in (WARNING, INFO)}
    issues = [i for i in issues if _LEVELS[i.severity] >= _LEVELS[a.min]]
    if a.json:
        print(json.dumps([i.__dict__ for i in issues], ensure_ascii=False, indent=1))
    else:
        cur = None
        for i in issues:
            if i.graph != cur:
                cur = i.graph
                print(cur)
            print("  " + i.line())
        counts = {s: sum(1 for i in issues if i.severity == s) for s in (ERROR, WARNING, INFO)}
        summary = f"{len(graphs)} graphs: {counts[ERROR]} errors, {counts[WARNING]} warnings, {counts[INFO]} info"
        hid = [f"{n} {s}{'s' if s == WARNING and n != 1 else ''}" for s, n in hidden.items() if n]
        if hid:
            low = INFO if hidden[INFO] else WARNING
            summary += f" ({', '.join(hid)} hidden, --min {low} to show)"
        print(summary)
    return 1 if any(i.severity == ERROR for i in issues) else 0


def register(sub) -> None:
    s = sub.add_parser("lint", help="check graphs for broken references and structural problems")
    s.add_argument("graphs", nargs="*", help="graphs to check (default: all)")
    s.add_argument("--changed", action="store_true", help="only graphs in files changed since HEAD (git)")
    s.add_argument("--min", choices=[INFO, WARNING, ERROR], default=WARNING, help="lowest severity to report")
    s.add_argument("--kind", choices=["bt", "fsm", "dt"], help="only graphs of this kind")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_lint)
