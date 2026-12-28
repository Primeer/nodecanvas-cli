"""``nodecanvas-cli verify --unity``: load graphs in the open Unity Editor and report what NodeCanvas sees.

The Editor is driven through the Unity CLI (``unity command script eval --file``; ``eval_file`` on a Pipeline
package older than 1.0), which talks to the project's Pipeline package (``com.unity.pipeline``). nodecanvas-cli
waits for script compilation, then re-imports each graph, deserializes and validates it, and collects node/task
warnings, Missing wrappers that survived loading, and console messages logged meanwhile.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from . import fsjson
from .bindings import reflected_calls, saved_binding_losses
from .container import ContainerError, Slot, UnityFile
from .csharp import scan
from .lint import static_issues
from .model import Graph, GraphError, walk
from .unity import (
    Editor,
    GraphSnapshot,
    Target,
    UnityFailed,
    UnityUnavailable,
    cs_string,
    graph_parameters,
    read_report,
    render_snippet,
    target_of,
    unity_executable,
)

SNIPPET = Path(__file__).with_name("unity_verify.cs.txt")
# Warnings the NodeCanvas editor shows for a graph asset viewed without an owner; not a defect of the graph.
CONTEXT_WARNINGS = ("target agent is null",)
STATUS_TEXT = {
    "unresolved-reference": "Unity cannot resolve an object reference in the file",
    "not-loaded": "Unity could not load the asset as a NodeCanvas graph",
    "deserialize-failed": "NodeCanvas failed to deserialize the graph",
    "owner-not-found": "no GraphOwner with this file id in the prefab or scene",
    "compilation-failed": "Unity script compilation failed. See the Editor console",
    "editor-busy": "Unity began compiling or importing again. Retry after it finishes",
    "scene-not-open": "skipped: the scene is not open in the Editor",
    "exception": "verification threw an exception",
}


def build_snippet(
    targets: Iterable[Target],
    resave: bool,
    snapshots: Optional[Dict[Target, GraphSnapshot]] = None,
    checks: Optional[Dict[Target, Tuple[int, int, bool]]] = None,
    file_hashes: Optional[Dict[str, str]] = None,
) -> str:
    targets = list(targets)
    expected = [(checks or {}).get(t, (-1, -1, False)) for t in targets]
    return render_snippet(
        SNIPPET,
        RESAVE="true" if resave else "false",
        **graph_parameters(targets, snapshots),
        FILE_HASHES=", ".join(cs_string((file_hashes or {}).get(path, "")) for path, _ in targets),
        NODE_COUNTS=", ".join(str(n) for n, _, _ in expected),
        VARIABLE_COUNTS=", ".join(str(v) for _, v, _ in expected),
        CAN_RESAVE=", ".join("true" if ok else "false" for _, _, ok in expected),
    )


def parse_report(doc) -> dict:
    report = read_report(doc, "nodecanvas_cli_verify", "verification")
    windows = report.get("windows", [])
    if not isinstance(windows, list) or not all(isinstance(w, str) for w in windows):
        raise UnityFailed("invalid verification report: editor windows")
    for row in report["graphs"]:
        for key, fields in (("issues", ("severity", "at", "text")), ("console", ("type", "text"))):
            entries = row.get(key, [])
            if not isinstance(entries, list) or any(
                not isinstance(item, dict) or any(not isinstance(item.get(field), str) for field in fields)
                for item in entries
            ):
                raise UnityFailed(f"invalid verification report: {key} for {row['path']}")
        if type(row.get("saved", False)) is not bool or any(
            item.get("code") is not None and not isinstance(item["code"], str) for item in row.get("issues", [])
        ):
            raise UnityFailed("invalid verification report: saved flag or issue code")
        if any(item["severity"] not in ("error", "warning", "info") for item in row.get("issues", [])):
            raise UnityFailed("invalid verification report: issue severity")
        if row["status"] == "ok" and any(type(row.get(k)) is not int for k in ("nodes", "variables", "prime")):
            raise UnityFailed("invalid verification report: missing node or variable counts")
    return report


# ---------------------------------------------------------------------------- command


def _missing_wrappers(g: Graph) -> int:
    """Missing* wrappers saved in the file (variables, nodes, tasks)."""
    n = sum(1 for v in g.variables.values() if "MissingVariableType" in fsjson.type_name(v))
    for owner in list(g.nodes) + list(g.connections):
        n += sum(1 for _, d in walk(owner) if "Framework.Internal.Missing" in (fsjson.type_name(d)))
    return n


def _compare(g: Graph, r: dict) -> List[Tuple[str, str, str]]:
    out = []
    wrappers = _missing_wrappers(g)
    if wrappers and not any("missing" in (i.get("text") or "") for i in r.get("issues", [])):
        out.append(
            (
                "info",
                "-",
                f"{wrappers} Missing wrapper(s) in the file were restored on load "
                "(`nodecanvas-cli lint --min info` lists them; --resave drops them)",
            )
        )
    if r.get("nodes") is not None and r["nodes"] != len(g.nodes):
        out.append(("error", "-", f"Unity loaded {r['nodes']} nodes, the file has {len(g.nodes)}"))
    if r.get("variables") is not None and r["variables"] != len(g.variables):
        out.append(("error", "bb", f"Unity loaded {r['variables']} variables, the file has {len(g.variables)}"))
    if g.nodes and r.get("prime") not in (None, 0):
        out.append(("error", "#0", f"Unity's start node is #{r['prime']}, nodecanvas-cli's is #0"))
    return out


def _console(entries: List[dict], verbose: bool) -> List[Tuple[str, str]]:
    sev = {"Error": "error", "Exception": "error", "Assert": "error", "Warning": "warning"}
    out, seen = [], set()
    for e in entries:
        s = sev.get(e.get("type", ""), "info")
        if s == "info" and not verbose:
            continue
        text = re.sub(r"</?b>", "", (e.get("text") or "").strip().split("\n")[0])
        # NodeCanvas logs reach us twice: from its own logger ("(Tag) text") and forwarded to the
        # console ("(Tag Error): text")
        text = re.sub(r"^\((.+?)(?: (?:Error|Warning|Log|Exception|Assert))?\):? ", r"(\1) ", text)
        if (s, text) in seen:
            continue
        seen.add((s, text))
        out.append((s, text[:300]))
    return out


def _changed_slots(ws, quiet: bool) -> List[Slot]:
    paths = ws.changed_paths()
    affected_types: set[str] = set()
    for path in sorted(paths):
        if not path.endswith(".cs") or not path.startswith(("Assets/", "Packages/")):
            continue
        old = ws.head_bytes(path)
        try:
            current = ws.project.abs(path).read_bytes()
        except OSError:
            current = None
        for source in (old, current):
            if source is not None:
                affected_types.update(decl.full_name for decl in scan(source.decode("utf-8-sig", "replace"), path))

    selected = {s.address for s in ws.slots if s.path in paths}
    if affected_types:
        matches = {}
        for graph in ws.all_graphs():
            for call in reflected_calls(graph):
                declaring = call.member[0]
                if declaring not in matches:
                    decl = ws.schema.find(declaring)
                    matches[declaring] = declaring in affected_types or (
                        decl is not None and any(base.full_name in affected_types for base in ws.schema.chain(decl))
                    )
                if matches[declaring]:
                    selected.add(graph.loaded.slot.address)
                    break
    slots = [s for s in ws.slots if s.address in selected]
    parents = ws.parents_of(slots) if slots else []
    if parents and not quiet:
        print(f"also checking {len(parents)} parent graph(s) of changed subgraphs", file=sys.stderr)
    return slots + parents


def _saved_losses(ws, graph: Graph, head_files: dict):
    slot = graph.loaded.slot
    if slot.path not in head_files:
        head_files[slot.path] = ws.head_bytes(slot.path)
    data = head_files[slot.path]
    if data is None:
        return []
    try:
        old = UnityFile(ws.project.abs(slot.path), slot.path, data)
        matches = [s for s in old.slots() if s.graph_key == slot.graph_key and s.anchor == slot.anchor]
        if len(matches) == 1:
            return list(saved_binding_losses(Graph(old.load(matches[0])), graph))
    except (ContainerError, GraphError, ValueError):
        pass
    return []


def cmd_verify(ws, a) -> int:
    if not a.unity:
        print(
            "error: verify runs in the Unity Editor; pass --unity (`nodecanvas-cli lint` does the static checks)",
            file=sys.stderr,
        )
        return 2
    if a.changed and a.graphs:
        print("error: name graphs or pass --changed, not both", file=sys.stderr)
        return 2
    if a.changed:
        slots = _changed_slots(ws, quiet=a.json)
        if a.kind:
            slots = [s for s in slots if ws.load(s).kind == a.kind]
        if not slots:
            print(
                json.dumps({"unity": None, "graphs": []})
                if a.json
                else "no changed graphs (git diff HEAD + untracked files)"
            )
            return 0
    elif a.graphs:
        slots = [ws.find(q, a.kind) for q in a.graphs]
    else:
        print("error: name graphs to verify or pass --changed", file=sys.stderr)
        return 2
    seen, unique = set(), []
    for s in slots:
        if s.address not in seen:
            seen.add(s.address)
            unique.append(s)
    slots = unique

    exe = unity_executable()
    if exe is None:
        print("error: the Unity CLI (`unity`) is not on PATH; install it or set NODECANVAS_CLI_UNITY", file=sys.stderr)
        return 2
    # Retain the working-tree state even if Unity reserializes the asset.
    before = {}
    snapshots = {}
    file_hashes = {}
    head_files: Dict[str, Optional[bytes]] = {}
    history_losses = {}
    checks = {}
    static = {}
    for slot in slots:
        graph = ws.load(slot)
        before[slot.address] = graph
        snapshots[target_of(slot)] = GraphSnapshot.capture(graph)
        if a.resave and not slot.bound:
            file_hashes[slot.path] = hashlib.sha256(graph.loaded.file.original).hexdigest()
        history_losses[slot.address] = _saved_losses(ws, graph, head_files)
        static[slot.address] = static_issues(ws, graph)
        eligible = not history_losses[slot.address] and not any(i.severity == "error" for i in static[slot.address])
        checks[target_of(slot)] = len(graph.nodes), len(graph.variables), eligible

    editor = Editor(exe, ws.project.root, a.timeout)
    log = lambda m: print(m, file=sys.stderr)  # noqa: E731
    try:
        editor.connect(a.timeout, log)
    except UnityFailed as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except UnityUnavailable as e:
        print(
            f"error: no Unity Editor with the Pipeline package is reachable for {ws.project.root}: {e}\n"
            "  open the project in Unity (add the package once with `unity pipeline install`) and try again",
            file=sys.stderr,
        )
        return 2
    try:
        snippet = build_snippet([target_of(s) for s in slots], a.resave, snapshots, checks, file_hashes)
        report = parse_report(editor.run(snippet, log, retry=not a.resave))
    except UnityUnavailable as e:
        print(f"error: the Unity Editor stopped answering: {e}", file=sys.stderr)
        return 2
    except UnityFailed as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    by_target = {(r.get("path"), r.get("anchor") or ""): r for r in report.get("graphs", [])}
    if by_target.keys() != snapshots.keys():
        print("error: the Unity verification report did not match the requested graphs", file=sys.stderr)
        return 1
    rows = []
    failed = False
    for s in slots:
        r = by_target[target_of(s)]
        g = before[s.address]
        issues = []
        for issue in r.get("issues", []):
            msg = issue["text"]
            if not issue.get("code") and any(w in msg for w in CONTEXT_WARNINGS):
                continue
            sev = issue["severity"]
            if msg.startswith("* "):
                sev, msg = "error", msg[2:]
            issues.append((sev, issue["at"], msg, issue.get("code")))
        if r["status"] == "ok":
            issues += [(sev, at, msg, None) for sev, at, msg in _compare(g, r)]
        issues += [(i.severity, i.at, f"[{i.code}] {i.message}", i.code) for i in static[s.address]]
        issues += [("error", at, msg, "lost-binding") for at, msg in history_losses.get(s.address, [])]
        console = _console(r.get("console", []), a.verbose)
        status = r.get("status", "?")
        bad = (
            status not in ("ok", "scene-not-open")
            or any(i[0] == "error" for i in issues)
            or any(c[0] == "error" for c in console)
        )
        failed = failed or bad
        rows.append(
            {
                "graph": s.address,
                "status": status,
                "nodes": r.get("nodes"),
                "variables": r.get("variables"),
                "prime": r.get("prime"),
                "saved": r.get("saved", False),
                "issues": [
                    {**{"severity": sev, "at": at, "message": msg}, **({"code": code} if code else {})}
                    for sev, at, msg, code in issues
                ],
                "console": [{"severity": c[0], "message": c[1]} for c in console],
                "ok": not bad,
            }
        )
    if a.json:
        print(json.dumps({"unity": report.get("unity"), "graphs": rows}, ensure_ascii=False, indent=1))
        return 1 if failed else 0
    if report.get("windows"):
        print(
            "note: NodeCanvas editor window open (" + ", ".join(report["windows"]) + "); "
            "close it if it shows one of these graphs, it may hold stale data"
        )
    for row in rows:
        mark = "FAIL" if not row["ok"] else ("skip" if row["status"] == "scene-not-open" else "ok  ")
        if row["status"] == "ok":
            detail = f"nodes={row['nodes']} vars={row['variables']}" + (" resaved" if row["saved"] else "")
        else:
            detail = STATUS_TEXT.get(row["status"], row["status"])
        print(f"{mark} {row['graph']}  {detail}")
        for i in row["issues"]:
            label = f"[{i['code']}] " if i.get("code") else ""
            if i["message"].startswith(label):
                label = ""
            print(f"  {i['severity']:<7} {i['at']:<10} {label}{i['message']}")
        for c in row["console"]:
            print(f"  {c['severity']:<7} {'console':<10} {c['message']}")
    bad_count = sum(1 for r in rows if not r["ok"])
    skipped = sum(1 for r in rows if r["status"] == "scene-not-open")
    checked = len(rows) - skipped
    noun = "graph" if checked == 1 else "graphs"
    summary = f"{checked} {noun} checked in Unity {report.get('unity', '?')}, {bad_count} with problems"
    print(f"{summary}, {skipped} skipped" if skipped else summary)
    return 1 if failed else 0


def register(sub) -> None:
    s = sub.add_parser("verify", help="load graphs in the open Unity Editor and report NodeCanvas errors")
    s.add_argument("graphs", nargs="*", help="graphs to verify")
    s.add_argument("--unity", action="store_true", help="run the check in the open Unity Editor (required)")
    s.add_argument(
        "--changed", action="store_true", help="verify edited graphs and graphs affected by C# edits since HEAD (git)"
    )
    s.add_argument(
        "--resave",
        action="store_true",
        help="re-serialize graph assets when validation preserves bindings (changes files)",
    )
    s.add_argument(
        "--timeout", type=float, default=300, help="seconds to wait for compilation and the check (default 300)"
    )
    s.add_argument("--verbose", action="store_true", help="also show info-level console messages")
    s.add_argument("--kind", choices=["bt", "fsm", "dt"], help="pick the graph of this kind when the name is ambiguous")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_verify)
