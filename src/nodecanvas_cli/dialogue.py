"""Dialogue Tree texts: ``dt export`` / ``dt import`` (CSV or JSON) and ``dt lint``.

A row is one statement: a StatementNode's text, or one choice of a MultipleChoiceNode. Rows are keyed
by the node ``_UID`` (plus the choice number), so the file survives structural edits; nodes without a
UID fall back to ``#id`` keys (with a warning) unless ``--assign-uids`` writes UIDs first. ``import``
only touches texts, meta and translations — never structure — and detects rows whose statement changed
in the asset since the export (``rev`` column).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import sys
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import fsjson
from .build import Builder
from .errors import NodeCanvasCliError
from .lint import ERROR, INFO, WARNING, Issue
from .model import Graph
from .schema import simple_name
from .serialized import NODE_UID, jump_target
from .storage import Change

FIXED = ["graph", "key", "node", "actor", "kind", "index", "text", "meta"]
TAIL = ["original", "rev"]
SHORT_LOCALES = {
    "zh": "Chinese",
    "en": "English",
    "fr": "French",
    "de": "German",
    "el": "Greek",
    "it": "Italian",
    "ja": "Japanese",
    "ru": "Russian",
    "es": "Spanish",
}
STATEMENT_ORDER = ("_text", "_audio", "_meta", "_localizations")
INSTIGATOR = "SELF"


class DialogueError(NodeCanvasCliError):
    pass


# ---------------------------------------------------------------------------- locales


def locale_enum(ws) -> Dict[str, int]:
    """``name -> value`` of the project's ``Locales`` enum (NodeCanvas lets projects edit it)."""
    decl = ws.schema.find("NodeCanvas.DialogueTrees.Locales") or ws.schema.find_simple("Locales")
    if decl is None or decl.kind != "enum":
        raise DialogueError("the Locales enum (NodeCanvas.DialogueTrees.Locales) is not found")
    return {name: val for val, name in decl.enum_values().items()}


def resolve_locale(ws, token: str) -> Tuple[str, int]:
    enum = locale_enum(ws)
    name = SHORT_LOCALES.get(token.lower(), token)
    for n, v in enum.items():
        if n.lower() == name.lower():
            if v == 0:
                raise DialogueError("Default is the main text column, not a translation")
            return n, v
    raise DialogueError(f"unknown locale {token!r}; known: " + ", ".join(n for n in enum if n != "Default"))


# ---------------------------------------------------------------------------- statements


def statements(g: Graph):
    """Yield ``(node, kind, index, statement dict)`` in node order; index is 1-based for choices."""
    for n in g.nodes:
        t = simple_name(fsjson.type_name(n))
        if t == "StatementNode" and isinstance(n.get("statement"), dict):
            yield n, "say", "", n["statement"]
        elif t == "MultipleChoiceNode":
            for i, ch in enumerate(n.get("availableChoices") or []):
                if isinstance(ch, dict) and isinstance(ch.get("statement"), dict):
                    yield n, "choice", str(i + 1), ch["statement"]


Locale = Tuple[str, int]


def locale_columns(ws, columns: List[str]) -> Dict[str, Locale]:
    out = {}
    seen = set()
    for column in columns:
        locale = resolve_locale(ws, column)
        if locale[1] in seen:
            raise DialogueError(f"duplicate translation column for {locale[0]}")
        seen.add(locale[1])
        out[column] = locale
    return out


def translations(st: dict) -> Dict[str, str]:
    loc = st.get("_localizations")
    if isinstance(loc, list):
        pairs = [(e["Key"], e.get("Value")) for e in loc if isinstance(e, dict) and "Key" in e]
    elif isinstance(loc, dict):
        pairs = list(loc.items())
    else:
        return {}
    return {str(k): v.get("text") or "" for k, v in pairs if isinstance(v, dict)}


def translation(texts: Dict[str, str], locale: Locale) -> str:
    name, number = locale
    return texts.get(str(number), texts.get(name, ""))


def rev(st: dict) -> str:
    """Fingerprint of everything import may change in a statement."""
    payload = json.dumps(
        [st.get("_text", ""), st.get("_meta", ""), sorted((str(k), v) for k, v in translations(st).items())],
        ensure_ascii=False,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


def _update_translation(value: dict, text: str) -> None:
    if text:
        value["text"] = text
    else:
        value.pop("text", None)


def set_statement(st: dict, text: str, meta: str, locs: Dict[Locale, str]) -> bool:
    """Only update requested fields. A localization may also contain a clip or custom data."""
    before = fsjson.dumps(st)
    if text != st.get("_text", ""):
        st["_text"] = text
    if meta:
        st["_meta"] = meta
    else:
        st.pop("_meta", None)
    if locs:
        current = st.get("_localizations")
        if current is None:
            current = []
        for (name, number), value in locs.items():
            if isinstance(current, dict):
                numeric = str(number) in current or (
                    name not in current and current and all(k.isdigit() for k in current)
                )
                key = str(number) if numeric else name
                item = current.setdefault(key, {})
                if not isinstance(item, dict):
                    raise DialogueError(f"invalid translation for {name}")
                _update_translation(item, value)
                if not item:
                    del current[key]
            elif isinstance(current, list):
                entry = next((e for e in current if isinstance(e, dict) and e.get("Key") == number), None)
                if entry is None:
                    entry = {"Key": number}
                    current.append(entry)
                item = entry.setdefault("Value", {})
                if not isinstance(item, dict):
                    raise DialogueError(f"invalid translation for {name}")
                _update_translation(item, value)
                if not item and len(entry) == 2:
                    current.remove(entry)
            else:
                raise DialogueError("invalid localizations in statement")
        if current:
            st["_localizations"] = current
        else:
            st.pop("_localizations", None)
    ordered = {k: st[k] for k in STATEMENT_ORDER if k in st}
    ordered.update({k: v for k, v in st.items() if k not in ordered})
    st.clear()
    st.update(ordered)
    return fsjson.dumps(st) != before


def row_key(g: Graph, node: dict, index: str) -> str:
    uid = node.get(NODE_UID)
    base = uid if uid else f"#{g.nid(node)}"
    return f"{base}:{index}" if index else base


# ---------------------------------------------------------------------------- export


def dt_graphs(ws, names: List[str]) -> List[Graph]:
    graphs = [ws.graph(q, "dt") for q in names] if names else [g for g in ws.all_graphs() if g.kind == "dt"]
    if not graphs:
        raise DialogueError("no Dialogue Trees in the project")
    return list({g.loaded.slot.address: g for g in graphs}.values())


def assign_uids(ws, graphs: List[Graph]) -> Tuple[int, List[Graph]]:
    count = 0
    changed = []
    for g in graphs:
        fresh: List[dict] = []
        for n, _, _, _ in statements(g):
            if not n.get(NODE_UID) and all(n is not f for f in fresh):
                n[NODE_UID] = str(uuid.uuid4())
                fresh.append(n)
        if fresh:
            Builder(ws, g).normalize(fresh)  # FullSerializer field order (_UID among the Node base fields)
            changed.append(g)
            count += len(fresh)
    return count, changed


def cmd_export(ws, a) -> int:
    graphs = dt_graphs(ws, a.graphs)
    cols = [t.strip() for t in (a.locales or "").split(",") if t.strip()]
    locales = locale_columns(ws, cols)
    count, changed = assign_uids(ws, graphs) if a.assign_uids else (0, [])
    rows, no_uid = [], set()
    for g in graphs:
        for node, kind, index, st in statements(g):
            if not node.get(NODE_UID):
                no_uid.add(g.name)
            tr = translations(st)
            row = {
                "graph": g.loaded.slot.address,
                "key": row_key(g, node, index),
                "node": f"#{g.nid(node)}",
                "actor": node.get("_actorName") or INSTIGATOR,
                "kind": kind,
                "index": index,
                "text": st.get("_text", ""),
                "meta": st.get("_meta", ""),
            }
            for col, locale in locales.items():
                row[col] = translation(tr, locale)
            row["original"] = st.get("_text", "")
            row["rev"] = rev(st)
            rows.append(row)
    for name in sorted(no_uid):
        print(
            f"warning: {name}: nodes without _UID are keyed by #id; keys shift when nodes are added or removed "
            "(use --assign-uids to give them UIDs)",
            file=sys.stderr,
        )
    header = FIXED + cols + TAIL
    if a.format == "json":
        text = json.dumps(rows, ensure_ascii=False, indent=1) + "\n"
    else:
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=header, lineterminator="\r\n")
        w.writeheader()
        w.writerows(rows)
        text = buf.getvalue()
    outputs = []
    if a.output:
        path = Path(a.output)
        if path.suffix.lower() in (".asset", ".prefab", ".unity", ".meta"):
            raise DialogueError(f"refusing to overwrite a Unity asset: {path}")
        encoding = "utf-8-sig" if a.format == "csv" else "utf-8"
        outputs.append(Change(path, text.encode(encoding), path.read_bytes() if path.exists() else None))
    if changed or outputs:
        ws.save_many(changed, outputs)
    if count:
        print(f"assigned {count} UIDs (graphs saved)", file=sys.stderr)
    if a.output:
        print(f"exported {len(rows)} lines from {len(graphs)} dialogue trees to {a.output}", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


# ---------------------------------------------------------------------------- import


def read_rows(path: Path) -> List[dict]:
    raw = path.read_bytes().decode("utf-8-sig")
    try:
        if path.suffix.lower() == ".json" or raw.lstrip().startswith("["):
            rows = fsjson.load_input(raw)
            if not isinstance(rows, list):
                raise DialogueError("the JSON file must hold a list of rows")
        else:
            reader = csv.DictReader(io.StringIO(raw, newline=""), strict=True)
            header = reader.fieldnames or []
            if len(set(header)) != len(header):
                raise DialogueError("duplicate CSV column")
            rows = list(reader)
    except (ValueError, RecursionError, csv.Error) as e:
        raise DialogueError(f"{path}: invalid dialogue data: {e}") from e
    for i, row in enumerate(rows, start=2):
        if not isinstance(row, dict) or None in row or any(not isinstance(v, str) for v in row.values()):
            raise DialogueError(f"line {i}: expected a complete row of text fields")
        if not row.get("graph", "").strip() or not row.get("key", "").strip():
            raise DialogueError(f"line {i}: graph and key are required")
        if not ({"text", "meta"} & row.keys() or row.keys() - set(FIXED + TAIL)):
            raise DialogueError(f"line {i}: expected text, meta or a translation")
    return rows


def statement_index(g: Graph) -> Dict[str, dict]:
    """Index both stable UIDs and positional keys for exports made before UID assignment."""
    out = {}
    for node, _, index, st in statements(g):
        fallback = f"#{g.nid(node)}" + (f":{index}" if index else "")
        for key in {row_key(g, node, index), fallback}:
            if key in out:
                raise DialogueError(f"{g.name}: duplicate statement key {key}")
            out[key] = st
    return out


def cmd_import(ws, a) -> int:
    rows = read_rows(Path(a.file))
    if not rows:
        print("nothing to import")
        return 0
    loc_cols = list(dict.fromkeys(c for row in rows for c in row if c not in FIXED + TAIL))
    locales = locale_columns(ws, loc_cols)
    graphs: Dict[str, Optional[Graph]] = {}
    indexes: Dict[str, Dict[str, dict]] = {}
    seen = set()
    changed_graphs: Dict[str, Graph] = {}
    changed, same, missing, conflicts = [], 0, [], []
    for i, row in enumerate(rows, start=2):
        gname, key = row.get("graph", ""), row.get("key", "")
        if gname not in graphs:
            try:
                graphs[gname] = ws.graph(gname, "dt")
            except (NodeCanvasCliError, OSError, UnicodeError) as e:
                graphs[gname] = None
                missing.append(f"line {i}: graph {gname!r}: {e}")
        g = graphs[gname]
        if g is None:
            continue
        address = g.loaded.slot.address
        if address not in indexes:
            indexes[address] = statement_index(g)
        st = indexes[address].get(key)
        if st is None:
            missing.append(f"line {i}: {g.name} {key} not found")
            continue
        if id(st) in seen:
            raise DialogueError(f"line {i}: duplicate row for {address} {key}")
        seen.add(id(st))
        current = translations(st)
        locs = {
            locale: row[col]
            for col, locale in locales.items()
            if col in row and row[col] != translation(current, locale)
        }
        text = row.get("text", st.get("_text", ""))
        meta = row.get("meta", st.get("_meta", ""))
        if text == st.get("_text", "") and meta == st.get("_meta", "") and not locs:
            same += 1
            continue
        if row.get("rev") and row["rev"] != rev(st):
            conflicts.append(
                f"line {i}: {g.name} {key}: changed in the asset since the export "
                f"(was {row.get('original', '')!r}, now {st.get('_text', '')!r})"
            )
            continue
        if set_statement(st, text, meta, locs):
            changed.append(f"{g.name} {key}: {row.get('text', '')[:60]!r}")
            changed_graphs[g.loaded.slot.address] = g
    for line in changed:
        print("changed   " + line)
    for line in conflicts:
        print("conflict  " + line)
    for line in missing:
        print("not found " + line)
    print(f"{len(changed)} changed, {same} unchanged, {len(conflicts)} conflicts, {len(missing)} not found")
    if a.dry_run:
        print("dry run: nothing written")
    else:
        ws.save_many(changed_graphs.values())
        for addr in changed_graphs:
            print(f"saved {addr}")
    return 1 if conflicts or missing else 0


# ---------------------------------------------------------------------------- lint


def lint_dialogue(ws, g: Graph, locales: List[Tuple[str, int]]):
    name = g.loaded.slot.address
    out = []
    actors = {p.get("_keyName") for p in g.actors}
    uids = {n.get(NODE_UID) for n in g.nodes if n.get(NODE_UID)}
    for n in g.nodes:
        at = f"#{g.nid(n)}"
        t = simple_name(fsjson.type_name(n))
        actor = n.get("_actorName")
        if (
            actor
            and actor != INSTIGATOR
            and actor not in actors
            and t in ("StatementNode", "MultipleChoiceNode", "ActionNode", "ConditionNode")
        ):
            out.append(
                Issue(name, at, WARNING, "unknown-actor", f"actor {actor!r} is not among the tree's actor parameters")
            )
        if t == "Jumper":
            uid = jump_target(n)
            if not uid or uid not in uids:
                out.append(Issue(name, at, ERROR, "jump-missing", f"Jump target {uid or '(none)'} does not exist"))
        if t == "MultipleChoiceNode":
            outs = len(g.out.get(g.nid(n), []))
            for i, _ in enumerate(n.get("availableChoices") or []):
                if i >= outs:
                    out.append(Issue(name, at, WARNING, "choice-unlinked", f"choice {i + 1} leads nowhere"))
    for n, kind, index, st in statements(g):
        at = f"#{g.nid(n)}" + (f":{index}" if index else "")
        if not (st.get("_text") or "").strip():
            out.append(
                Issue(name, at, WARNING, "empty-text", "empty " + ("choice" if kind == "choice" else "statement"))
            )
        tr = translations(st)
        for lname, val in locales:
            if not translation(tr, (lname, val)).strip():
                out.append(Issue(name, at, INFO, "missing-translation", f"no {lname} text"))
    return out


def cmd_lint(ws, a) -> int:
    graphs = dt_graphs(ws, a.graphs)
    locales = [resolve_locale(ws, t.strip()) for t in (a.locales or "").split(",") if t.strip()]
    issues = [i for g in graphs for i in lint_dialogue(ws, g, locales)]
    levels = {INFO: 0, WARNING: 1, ERROR: 2}
    issues = [i for i in issues if levels[i.severity] >= levels[a.min]]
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
        print(f"{len(graphs)} dialogue trees: {counts[ERROR]} errors, {counts[WARNING]} warnings, {counts[INFO]} info")
    return 1 if any(i.severity == ERROR for i in issues) else 0


def register(sub) -> None:
    s = sub.add_parser("dt", help="Dialogue Tree texts: export / import (CSV, JSON) and checks")
    ds = s.add_subparsers(dest="dt_cmd", required=True)

    e = ds.add_parser("export", help="statements and choices as CSV (UTF-8 with BOM, for Excel) or JSON")
    e.add_argument("graphs", nargs="*", help="dialogue trees (default: all)")
    e.add_argument("--format", choices=["csv", "json"], default="csv")
    e.add_argument("--locales", help="translation columns, e.g. en,ru (names of the Locales enum or ISO codes)")
    e.add_argument("-o", "--output", help="file to write (default: stdout)")
    e.add_argument(
        "--assign-uids", action="store_true", help="give statement nodes without _UID one first (saves the graphs)"
    )
    e.set_defaults(func=cmd_export)

    i = ds.add_parser(
        "import", help="update texts, meta and translations from an exported file (structure is untouched)"
    )
    i.add_argument("file")
    i.add_argument("--dry-run", action="store_true")
    i.set_defaults(func=cmd_import)

    li = ds.add_parser(
        "lint", help="empty lines, choices leading nowhere, broken jumps, unknown actors, missing translations"
    )
    li.add_argument("graphs", nargs="*")
    li.add_argument("--locales", help="report statements without these translations")
    li.add_argument("--min", choices=["info", "warning", "error"], default="info")
    li.add_argument("--json", action="store_true")
    li.set_defaults(func=cmd_lint)
