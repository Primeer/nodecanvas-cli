"""Creating graph assets and moving subtrees between graphs (``new``, ``extract``, ``inline``, ``copy``)."""

from __future__ import annotations

import copy
import difflib
import fnmatch
import json
import re
import sys
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from . import fsjson
from .build import Builder
from .container import ContainerError, ObjectRef, UnityFile, value_of
from .errors import NodeCanvasCliError
from .layout import Layouter
from .lint import ERROR, Issue, introduced_issues, lint_graph
from .model import BT, DT, FSM, Graph, subtree, walk
from .ops import Editor, OpError, apply_ops
from .owners import find_external_var
from .schema import simple_name, variable_value_type
from .serialized import (
    NODE_UID,
    SUBGRAPH_NODES,
    SUBGRAPH_VARIABLE_ID,
    SUPPORTED_MAJOR,
    TARGET_NODE_UID,
    TARGET_VARIABLE_ID,
    VALUE,
    VARIABLE_ID,
    VARIABLE_MAP,
    remap_connections,
    set_position,
)
from .storage import Change
from .typedwalk import Usage, fragment_ref_usage, node_ref_slots, used_variables
from .views import change_view
from .yamlscalar import encode

GRAPH_TYPES = {"bt": BT, "fsm": FSM, "dt": DT}
DERIVED = {
    "bt": {"repeat": True, fsjson.TYPE: BT + "+DerivedSerializationData"},
    "fsm": None,
    "dt": {"actorParameters": [], fsjson.TYPE: DT + "+DerivedSerializationData"},
}
META = (
    "fileFormatVersion: 2\nguid: {guid}\nNativeFormatImporter:\n  externalObjects: {{}}\n"
    "  mainObjectFileID: 11400000\n  userData: \n  assetBundleName: \n  assetBundleVariant: \n"
)


class AssetError(NodeCanvasCliError):
    pass


# ---------------------------------------------------------------------- new asset


def _framework_version(ws) -> Optional[str]:
    """Use the serializer installed in the project, even if its assets predate an upgrade."""
    source = ws.schema.find("NodeCanvas.Framework.Internal.GraphSource")
    if source is None:
        return None
    for field in source.fields:
        if field.name == "FRAMEWORK_VERSION" and "const" in field.modifiers:
            match = re.fullmatch(r"(\d+)(?:\.\d+)?[fFdD]?", (field.init or "").strip())
            if match:
                version = match[0].rstrip("dDfF")
                if int(match[1]) != SUPPORTED_MAJOR:
                    raise AssetError(
                        f"NodeCanvas serialization version {version} is not supported ({SUPPORTED_MAJOR}.x only)"
                    )
                return version
    return None


def _asset_identity(ws, kind: str) -> Tuple[str, str, str]:
    """Copy just the script identity and serialization version, never other assets or user data."""
    identifier = f"NodeCanvas::{GRAPH_TYPES[kind]}"
    version = _framework_version(ws)
    for slot in ws.slots:
        if slot.bound or not slot.path.endswith(".asset"):
            continue
        g = ws.try_load(slot)
        if g is None or g.kind != kind:
            continue
        lines = ws.file(slot.path).lines
        script = value_of(lines, slot.doc_start, slot.doc_end, "m_Script")
        if not script:
            continue
        try:
            ref = ObjectRef.parse(script)
        except ContainerError:
            continue
        if ref.guid and ref.file_id:
            editor_id = value_of(lines, slot.doc_start, slot.doc_end, "m_EditorClassIdentifier")
            return ref.dump(), identifier if editor_id is None else editor_id, version or str(g.loaded.version or 3.33)
    decl = ws.schema.find(GRAPH_TYPES[kind])
    script_guid = ws.project.path_to_guid(decl.file) if decl is not None else None
    if not script_guid:
        raise AssetError(f"cannot find the {GRAPH_TYPES[kind]} script in the project to reference from a new asset")
    return ObjectRef(11500000, script_guid, 3).dump(), identifier, version or "3.33"


def make_asset(ws, rel: str, kind: str, data: dict, refs: List[ObjectRef]) -> UnityFile:
    """Build a standalone Unity asset with a canonical main file ID."""
    script, identifier, version = _asset_identity(ws, kind)
    lines = [
        "%YAML 1.1",
        "%TAG !u! tag:unity3d.com,2011:",
        "--- !u!114 &11400000",
        "MonoBehaviour:",
        "  m_ObjectHideFlags: 0",
        "  m_CorrespondingSourceObject: {fileID: 0}",
        "  m_PrefabInstance: {fileID: 0}",
        "  m_PrefabAsset: {fileID: 0}",
        "  m_GameObject: {fileID: 0}",
        "  m_Enabled: 1",
        "  m_EditorHideFlags: 0",
        f"  m_Script: {script}",
        *encode("m_Name", 2, Path(rel).stem),
        f"  m_EditorClassIdentifier: {identifier}",
        *encode("_serializedGraph", 2, fsjson.dumps(data)),
        "  _objectReferences:" if refs else "  _objectReferences: []",
        *("  - " + ref.dump() for ref in refs),
        "  _graphSource:",
        f"    _version: {version}",
        "    _category: ",
        "    _comments: ",
        "    _translation: {x: 0, y: 0}",
        "    _zoomFactor: 1",
        "  _haltSerialization: 0",
        "  _externalSerializationFile: {fileID: 0}",
        "",
    ]
    return UnityFile(ws.project.abs(rel), rel, "\n".join(lines).encode("utf-8"))


def empty_graph(kind: str) -> dict:
    return {
        "type": GRAPH_TYPES[kind],
        "nodes": [],
        "connections": [],
        "canvasGroups": [],
        "localBlackboard": {"_variables": {}},
        "derivedData": copy.deepcopy(DERIVED[kind]),
    }


def _check_new_path(ws, rel: str, allow_outside: bool = False) -> None:
    if not rel.endswith(".asset"):
        raise AssetError("the new graph path must end with .asset")
    if rel.startswith("/") or rel.startswith(".."):
        raise AssetError("the new graph must be inside the Unity project")
    if not (rel.startswith("Assets/") or rel.startswith("Packages/")):
        if not allow_outside:
            raise AssetError("the new graph must be inside Assets/ or Packages/ (or pass --allow-outside)")
        print(f"note: {rel} is outside Assets/ and Packages/; Unity will not import it", file=sys.stderr)
    for path in (rel, rel + ".meta"):
        dest = ws.project.abs(path)
        if dest.exists() or dest.is_symlink():
            raise AssetError(f"{path} already exists")


# ---------------------------------------------------------------------- copying subtrees


def _check_transfer(g: Graph) -> None:
    g.require_valid_links()
    for problem in g.variable_issues():
        raise AssetError(f"{g.name}: cannot transfer variables: {problem}")


def subtree_nodes(g: Graph, root: dict) -> List[dict]:
    _check_transfer(g)
    order = subtree(g, root)
    inside = {id(n) for n in order}
    for n in order[1:]:
        outside = [p for p in g.parents(n) if id(p) not in inside]
        if outside:
            raise AssetError(
                f"#{g.nid(n)} also has a parent outside the subtree (#{g.nid(outside[0])}); "
                "move or remove that link first"
            )
    return order


def object_ref_slots(ws, g: Graph, node: dict) -> List[Tuple[Any, Any]]:
    """``(container, key)`` of every int in ``node`` that indexes the graph's ``_objectReferences``."""
    return node_ref_slots(ws, node)


def _copy_references(src: Graph, dst: Graph, usage: Usage) -> None:
    # An integer with no known C# type must never be rewritten as if it were a reference.
    # It also cannot be silently copied when that would change the object it might denote.
    for index in range(len(src.refs)) if usage.unsafe else sorted(usage.maybe):
        ref = src.ref(index)
        if ref is None or (ref.is_null and index == 0):
            continue
        if ref != dst.ref(index) or (not ref.is_null and not ref.guid and src.loaded.slot.path != dst.loaded.slot.path):
            raise AssetError(
                f"{src.name}: cannot safely transfer possible object reference {index} without its field type"
            )
    for holder, key in usage.slots:
        index = int(holder[key])
        ref = src.ref(index)
        if ref is None and index != 0:
            raise AssetError(f"{src.name}: missing object reference at index {index}")
        if ref is None or ref.is_null:
            holder[key] = 0 if not dst.refs else dst.ref_index(ObjectRef(0))
        elif not ref.guid and src.loaded.slot.path != dst.loaded.slot.path:
            raise AssetError(f"{src.name}: cannot transfer a file-local object (fileID {ref.file_id}) to another file")
        else:
            holder[key] = dst.ref_index(ref)


def copy_variable(ws, src: Graph, dst: Graph, var: dict) -> dict:
    """A deep copy of a blackboard variable for dst, preserving any Unity references."""
    nv = copy.deepcopy(var)
    if src is not dst:
        _copy_references(src, dst, fragment_ref_usage(ws, nv, variable=True))
    return nv


def clone(
    ws, src: Graph, dst: Graph, nodes: List[dict], var_map: Dict[str, dict], keep_uid: bool = True
) -> Tuple[List[dict], List[dict]]:
    """Copy nodes and internal edges into a self-contained, zero-based fragment."""
    index = {src.nid(n): str(i) for i, n in enumerate(nodes)}
    copies = copy.deepcopy(nodes)
    conns = copy.deepcopy(src.internal_connections(nodes))
    remap_connections(conns, index)

    # Dialogue jumps use persistent UIDs, independently of the connection table.
    existing = {n[NODE_UID] for n in dst.nodes if n.get(NODE_UID)}
    uids: Dict[str, str] = {}
    for node in copies:
        uid = node.get(NODE_UID)
        if uid:
            if uid in uids:
                raise AssetError(f"{src.name}: duplicate node UID {uid}")
            uids[uid] = uid if keep_uid and uid not in existing else str(uuid.uuid4())
            node[NODE_UID] = uids[uid]
    for owner in copies + conns:
        owner.pop(fsjson.OBJECT_ID, None)
        for _, d in walk(owner):
            target = d.get(TARGET_NODE_UID)
            if target:
                if target in uids:
                    d[TARGET_NODE_UID] = uids[target]
                elif target not in existing:
                    raise AssetError(f"{src.name}: jump target {target} is outside the copied subtree")
            vid = d.get(TARGET_VARIABLE_ID)
            if vid and vid in var_map:
                d[TARGET_VARIABLE_ID] = var_map[vid][VARIABLE_ID]
                if "_name" in d:
                    d["_name"] = var_map[vid]["_name"]
        if src is not dst:
            _copy_references(src, dst, fragment_ref_usage(ws, owner))
    return copies, conns


# ---------------------------------------------------------------------- commands


def _print_views(ws, before: Dict[str, List[str]], graphs: List[Graph]) -> None:
    for g in graphs:
        addr = g.loaded.slot.address
        after = change_view(ws, g)
        print(f"== {addr}")
        if addr in before:
            diff = list(difflib.unified_diff(before[addr], after, "before", "after", n=1, lineterm=""))
            print("\n".join(diff[2:]) if diff else "(no visible change)")
        else:
            print("\n".join(after))


def _new_graph(ws, rel: str, kind: str) -> Tuple[UnityFile, Graph]:
    f = make_asset(ws, rel, kind, empty_graph(kind), [])
    slot = f.slots()[0]
    return f, Graph(f.load(slot))


def _finish(
    ws, a, created: List[Tuple[UnityFile, Graph, str]], changed: List[Graph], baseline: Optional[List[Issue]] = None
) -> int:

    after = (i for g in [c[1] for c in created] + changed for i in lint_graph(ws, g))
    errors = [i for i in introduced_issues(baseline or [], after) if i.severity == ERROR]
    for i in errors:
        print("lint: " + i.line())
    if errors and not getattr(a, "force", False):
        print("not saved: new lint errors (use --force)", file=sys.stderr)
        return 1
    if a.dry_run:
        print("dry run: nothing written")
        return 0
    meta = [Change(Path(str(f.abspath) + ".meta"), META.format(guid=guid).encode()) for f, _, guid in created]
    ws.save_many([g for _, g, _ in created] + changed, meta, new_paths=[f.relpath for f, _, _ in created])
    for f, g, guid in created:
        where = f.relpath if f.relpath.startswith(("Assets/", "Packages/")) else str(f.abspath)
        print(f"created {where} (guid {guid})")
    for g in changed:
        print(f"saved {g.loaded.slot.address}")
    return 0


def cmd_new(ws, a) -> int:
    rel = ws.project.require_relative(ws.project.resolve_path(a.path))
    _check_new_path(ws, rel, a.allow_outside)
    f, g = _new_graph(ws, rel, a.kind)
    b = Builder(ws, g)
    for spec in a.var or []:
        m = re.match(r"^\s*([^:=]+?)\s*:\s*([^=:]+?)\s*(?:=\s*(.*?))?\s*(:\s*pub(?:lic)?)?\s*$", spec)
        if not m:
            raise AssetError(f"--var {spec!r}: use Name:type[=value][:pub]")
        if m.group(1) in g.variables:
            raise AssetError(f"duplicate variable {m.group(1)!r}")
        value = None
        if m.group(3):
            try:
                value = fsjson.load_input(m.group(3))
            except json.JSONDecodeError:
                value = m.group(3)  # Plain text such as a URL is also a valid string value.
            except (ValueError, RecursionError) as error:
                raise AssetError(f"--var {spec!r}: {error}") from error
        g.blackboard["_variables"][m.group(1)] = b.new_variable(m.group(1), m.group(2), value, bool(m.group(4)))
    if a.source:
        if ":" not in a.source:
            raise AssetError("--from takes <graph>:<node>")
        src_name, node_ref = a.source.rsplit(":", 1)
        src = ws.graph(src_name)
        private = var_matcher(a.private_vars)
        _, created = copy_subtree(ws, src, node_ref, g, "root", None, True, public_vars=lambda n: not private(n))
        if created:
            print("created variables: " + ", ".join("$" + n for n in created))
        _warn_unmatched("--private-vars", a.private_vars, created)
    _print_views(ws, {}, [g])
    return _finish(ws, a, [(f, g, uuid.uuid4().hex)], [])


def cmd_extract(ws, a) -> int:
    g = ws.graph(a.graph, "bt")
    root = g.node(a.node)
    rel = ws.project.require_relative(ws.project.resolve_path(a.path))
    _check_new_path(ws, rel, a.allow_outside)
    nodes = subtree_nodes(g, root)
    usage = used_variables(g, nodes + g.internal_connections(nodes))
    baseline = lint_graph(ws, g)
    before = {g.loaded.slot.address: change_view(ws, g)}

    f, sub = _new_graph(ws, rel, "bt")
    sub.data["derivedData"] = copy.deepcopy(g.data.get("derivedData")) or sub.data["derivedData"]
    _copy_references(g, sub, fragment_ref_usage(ws, sub.data["derivedData"]))
    var_map: Dict[str, dict] = {}
    for name, v in g.variables.items():
        if v.get(VARIABLE_ID) in usage:
            nv = copy_variable(ws, g, sub, v)
            nv.pop("_isPublic", None)
            nv["_isPublic"] = True
            nv[fsjson.TYPE] = nv.pop(fsjson.TYPE)
            sub.blackboard["_variables"][name] = nv
            var_map[v[VARIABLE_ID]] = nv
    copies, conns = clone(ws, g, sub, nodes, var_map)
    sub.data["nodes"] = copies
    sub.data["connections"] = conns
    sub.reindex()
    rx, ry = Layouter.pos(root) or (0.0, 0.0)
    for c in copies:
        p = Layouter.pos(c) or (0.0, 0.0)
        set_position(c, p[0] - rx, p[1] - ry)
    sub.renumber()

    guid = uuid.uuid4().hex
    ws.register_new(f, sub, guid)
    ref_index = g.ref_index(ObjectRef(11400000, guid, 2))
    mapping = []
    order = [v.get(VARIABLE_ID) for v in g.variables.values()]
    for vid, mode in sorted(usage.items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else len(order)):
        v = g.var_by_id(vid)
        entry: dict = {SUBGRAPH_VARIABLE_ID: vid}
        if "w" in mode:
            entry["_canRead"] = True
        if "r" in mode or "w" not in mode:
            entry["_canWrite"] = True
        entry["_type"] = variable_value_type(v)
        entry["_name"] = v["_name"]
        entry[TARGET_VARIABLE_ID] = vid
        mapping.append(entry)
    spec = {
        fsjson.TYPE: "SubTree",
        SUBGRAPH_NODES["SubTree"]: {"raw": {VALUE: ref_index}},
        VARIABLE_MAP: {"raw": mapping},
    }
    if a.name:
        spec["_name"] = a.name
    ops = [{"op": "remove", "node": g.nid(k), "recursive": True} for k in g.children(root)]
    ops.append({"op": "replace", "node": g.nid(root), "with": spec})
    apply_ops(ws, g, ops)
    _print_views(ws, before, [sub, g])
    return _finish(ws, a, [(f, sub, guid)], [g], baseline)


def cmd_inline(ws, a) -> int:
    g = ws.graph(a.graph, "bt")
    node = g.node(a.node)
    if simple_name(fsjson.type_name(node)) != "SubTree":
        raise AssetError(f"#{g.nid(node)} is not a SubTree")
    ref = g.subgraph_ref(node)
    sub = ws.ref_graph(ref) if ref is not None else None
    if sub is None or not sub.nodes:
        raise AssetError("the SubTree has no (or an empty) graph assigned")
    if sub.kind != "bt" or sub.loaded.slot == g.loaded.slot:
        raise AssetError("inline requires a different Behaviour Tree")
    _check_transfer(g)
    nodes = subtree_nodes(sub, sub.prime)
    baseline = lint_graph(ws, g)
    before = {g.loaded.slot.address: change_view(ws, g)}
    var_map: Dict[str, dict] = {}
    literal = []
    for m in node.get(VARIABLE_MAP) or []:
        sid = m.get(SUBGRAPH_VARIABLE_ID)
        variable = sub.var_by_id(sid)
        if variable is None or sid in var_map:
            raise AssetError(f"{sub.name}: invalid or duplicate mapping for variable ID {sid!r}")
        vid = m.get(TARGET_VARIABLE_ID)
        parent = g.var_by_id(vid)
        if parent is None and m.get("_name"):
            external = find_external_var(ws, g, m["_name"])
            if external and external.get(VARIABLE_ID) and (not vid or external[VARIABLE_ID] == vid):
                parent = external
        if parent is not None:
            var_map[sid] = parent
        elif VALUE in m or not vid:
            literal.append(variable["_name"])
        else:
            raise AssetError(f"{g.name}: unresolved parent mapping for ${variable['_name']} ({vid})")
    if literal:
        raise AssetError(
            f"mapped to constants: {', '.join(literal)}; give them parent variables first (map op), then inline"
        )
    created_vars = []
    for name, v in sub.variables.items():
        if v.get(VARIABLE_ID) in var_map or "VariableSeperator" in fsjson.type_name(v):
            continue
        new_name = name
        while g.var_by_name(new_name) is not None:
            new_name = f"{new_name} ({sub.name})"
        nv = copy_variable(ws, sub, g, v)
        nv.pop("_isPublic", None)
        nv["_name"] = new_name
        nv[VARIABLE_ID] = v[VARIABLE_ID] if g.var_by_id(v[VARIABLE_ID]) is None else str(uuid.uuid4())
        g.blackboard["_variables"][new_name] = nv
        var_map[v[VARIABLE_ID]] = nv
        created_vars.append(new_name)
    copies, conns = clone(ws, sub, g, nodes, var_map)
    ed = Editor(ws, g)
    old_pos = ed.lay.pos(node)
    root = ed.graft(copies, conns)
    sub_root_pos = ed.lay.pos(root) or (0.0, 0.0)
    if old_pos is not None:
        ed.lay.translate([root], old_pos[0] - sub_root_pos[0], old_pos[1] - sub_root_pos[1])
    ed.replace_leaf(node, root)
    try:
        ed.validate_structure()
    except OpError as e:
        raise AssetError(str(e)) from e
    ed.layout()
    ed.b.normalize(g.nodes)
    g.renumber()
    _print_views(ws, before, [g])
    if created_vars:
        print("created variables: " + ", ".join("$" + n for n in created_vars))
    return _finish(ws, a, [], [g], baseline)


def _copy_actors(ws, src: Graph, dst: Graph, nodes: List[dict]) -> None:
    """Dialogue nodes address actors by name. Reuse existing bindings in the destination."""
    names = {n.get("_actorName") for n in nodes}
    known = {a.get("_keyName") for a in dst.actors}
    ids = {a.get(VARIABLE_ID) for a in dst.actors}
    for actor in src.actors:
        name = actor.get("_keyName")
        if not name or name not in names or name in known:
            continue
        if dst.data.get("derivedData") is None:
            dst.data["derivedData"] = copy.deepcopy(DERIVED["dt"])
        data = dst.data["derivedData"]
        if data.get("actorParameters") is None:
            data["actorParameters"] = []
        entry = copy.deepcopy(actor)
        _copy_references(src, dst, fragment_ref_usage(ws, entry))
        if entry.get(VARIABLE_ID) and entry[VARIABLE_ID] in ids:
            entry[VARIABLE_ID] = str(uuid.uuid4())
        data["actorParameters"].append(entry)
        ids.add(entry.get(VARIABLE_ID))
        known.add(name)


def copy_subtree(
    ws,
    src: Graph,
    node_ref: str,
    dst: Graph,
    parent_ref: str,
    index: Optional[int],
    create_vars: bool,
    public_vars: Union[bool, Callable[[str], bool]] = False,
):
    """Copy ``src``'s subtree at ``node_ref`` under ``parent_ref`` in ``dst`` (``root``: as the root of an
    empty graph). ``public_vars`` says which created variables are public: all, none, or by name.
    Returns ``(editor, created variable names)``."""

    if src.kind != dst.kind:
        raise AssetError(f"cannot copy a {src.kind} subtree to a {dst.kind} graph")
    _check_transfer(dst)
    root = src.node(node_ref)
    nodes = subtree_nodes(src, root)
    usage = used_variables(src, nodes + src.internal_connections(nodes))
    var_map: Dict[str, dict] = {}
    missing = []
    for vid in usage:
        v = src.var_by_id(vid)
        if v is None or not v.get("_name"):
            raise AssetError(f"{src.name}: missing variable name for {vid}")
        same = dst.var_by_id(vid) if dst is src else None
        match = same or dst.var_by_name(v["_name"])
        if match is not None and match.get(fsjson.TYPE) == v.get(fsjson.TYPE):
            var_map[vid] = match
        elif match is not None:
            raise AssetError(f"${v['_name']} exists in {dst.name} with another type")
        else:
            missing.append(v)
    if missing and not create_vars:
        raise AssetError(
            "missing in the destination: "
            + ", ".join(f"${v['_name']}" for v in missing)
            + " (pass --create-vars to add them)"
        )
    as_root = str(parent_ref).lower() == "root"
    if as_root and dst.nodes and dst.kind == "bt":
        raise AssetError(f"{dst.name} already has a root; give a parent node to attach the copy to")
    for v in missing:
        nv = copy_variable(ws, src, dst, v)
        nv.pop("_isPublic", None)
        if public_vars(v["_name"]) if callable(public_vars) else public_vars:
            nv["_isPublic"] = True
        nv[fsjson.TYPE] = nv.pop(fsjson.TYPE)
        if dst.var_by_id(nv[VARIABLE_ID]) is not None:
            nv[VARIABLE_ID] = str(uuid.uuid4())
        dst.blackboard["_variables"][nv["_name"]] = nv
        var_map[v[VARIABLE_ID]] = nv
    copies, conns = clone(ws, src, dst, nodes, var_map, keep_uid=False)
    if src.kind == "dt" and src is not dst:
        _copy_actors(ws, src, dst, nodes)
    ed = Editor(ws, dst)
    was_empty = not dst.nodes
    parent = None if as_root else (dst.node(parent_ref) if dst is not src else ed.node(parent_ref))
    newroot = ed.graft(copies, conns, parent, index)
    if parent is None:
        if was_empty:
            p = ed.lay.pos(newroot) or (0.0, 0.0)
            ed.lay.translate([newroot], -p[0], -p[1])
        ed.check_roots.append(newroot)
    else:
        ed.place_roots.append(newroot)
    try:
        ed.validate_structure()
    except OpError as e:
        raise AssetError(str(e)) from e
    ed.layout()
    ed.b.normalize(dst.nodes)
    dst.renumber()
    return ed, [v["_name"] for v in missing]


def var_matcher(patterns: Optional[List[str]]) -> Callable[[str], bool]:
    """Name predicate for --private-vars/--public-vars: absent matches nothing, a bare flag ("*") everything."""
    pats = patterns or []
    return lambda name: any(fnmatch.fnmatchcase(name, p) for p in pats)


def _warn_unmatched(flag: str, patterns: Optional[List[str]], created: List[str]) -> None:
    for p in patterns or []:
        if not any(fnmatch.fnmatchcase(n, p) for n in created):
            print(f"warning: {flag} {p!r} matches no created variable", file=sys.stderr)


def cmd_copy(ws, a) -> int:
    src = ws.graph(a.src)
    dst = src if a.dst in (a.src, ".") else ws.graph(a.dst)
    baseline = lint_graph(ws, dst)
    before = {dst.loaded.slot.address: change_view(ws, dst)}
    ed, created = copy_subtree(ws, src, a.node, dst, a.parent, a.index, a.create_vars, var_matcher(a.public_vars))
    _warn_unmatched("--public-vars", a.public_vars, created)
    _print_views(ws, before, [dst])
    summary = ed.layout_summary()
    if summary:
        print(summary)
    if created:
        print("created variables: " + ", ".join("$" + n for n in created))
    return _finish(ws, a, [], [dst], baseline)


def register(sub) -> None:
    s = sub.add_parser("new", help="create a new graph asset (with .meta)")
    s.add_argument("path", help="Assets/.../Name.asset")
    s.add_argument("--kind", choices=["bt", "fsm", "dt"], required=True)
    s.add_argument("--var", action="append", help='blackboard variable "Name:type[=value][:pub]", repeatable')
    s.add_argument(
        "--from",
        dest="source",
        help="start with a copy of <graph>:<node>; its variables are created public, "
        "like extract does, so the graph is ready to be a SubTree",
    )
    s.add_argument(
        "--private-vars",
        action="append",
        nargs="?",
        const="*",
        metavar="PATTERN",
        help="with --from: create the variables private; with a name glob (repeatable), only the matching ones",
    )
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--force", action="store_true")
    s.add_argument(
        "--allow-outside", action="store_true", help="allow a path outside Assets/ and Packages/ (for experiments)"
    )
    s.set_defaults(func=cmd_new)

    s = sub.add_parser("extract", help="move a BT subtree into a new SubTree asset and reference it in place")
    s.add_argument("graph")
    s.add_argument("node", help="root of the subtree")
    s.add_argument("path", help="Assets/.../NewSubTree.asset")
    s.add_argument("--name", help="node name for the SubTree")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--force", action="store_true")
    s.add_argument(
        "--allow-outside", action="store_true", help="allow a path outside Assets/ and Packages/ (for experiments)"
    )
    s.set_defaults(func=cmd_extract)

    s = sub.add_parser("inline", help="replace a SubTree node with a copy of its graph's nodes")
    s.add_argument("graph")
    s.add_argument("node", help="the SubTree node")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_inline)

    s = sub.add_parser("copy", help="copy a subtree into another (or the same) graph")
    s.add_argument("src")
    s.add_argument("node")
    s.add_argument("dst", help="destination graph (or . for the same graph)")
    s.add_argument("parent", help="node in the destination to attach the copy to, or 'root' for an empty graph")
    s.add_argument("--index", type=int)
    s.add_argument("--create-vars", action="store_true", help="create missing variables in the destination")
    s.add_argument(
        "--public-vars",
        action="append",
        nargs="?",
        const="*",
        metavar="PATTERN",
        help="make variables created by --create-vars public; with a name glob (repeatable), only the matching ones",
    )
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_copy)
