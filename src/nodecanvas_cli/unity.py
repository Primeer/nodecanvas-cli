"""Shared Unity CLI transport and report envelope for editor integration commands."""

from __future__ import annotations

import base64
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import Dict, Iterable, List, NamedTuple, Optional, Tuple

from .container import Slot
from .errors import NodeCanvasCliError
from .model import Graph

BUSY = (
    "if (EditorApplication.isCompiling || EditorApplication.isUpdating) return true; "
    'return EditorUtility.scriptCompilationFailed ? (object)"compilation-failed" : false;'
)
# Exit codes of the Unity CLI worth waiting out: no Editor answered, the request ran out of time, it is busy
# (loading, compiling, reloading scripts, Safe Mode).
TRANSIENT = {12, 14, 17}
BAD_ARGS = 2
COMMAND_FAILED = 6
COMMAND_MISSING = 13
AWAITING_INPUT = 18
# com.unity.pipeline 1.0.0-pre.1 removed `script eval_file`: `script eval --file` takes its place, with the timeout
# in seconds, and the result comes back as the bare value instead of an object.
EVAL_FILE_PIPELINE = (1, 0, 0)
DIALOG_HINT = (
    "answer it in the Editor, or list it with `unity command editor dialog` and press a button with "
    "`unity command editor dialog answer <id> <button>`"
)


class UnityUnavailable(NodeCanvasCliError):
    """The Editor cannot be reached, or is not ready yet."""

    def __init__(self, message: str, code: Optional[int] = None):
        super().__init__(message)
        self.code = code


class UnityFailed(NodeCanvasCliError):
    """The Editor answered, but the verification snippet did not run."""


class UnityTimeout(UnityFailed):
    """The overall deadline or an individual CLI command timed out."""


class CommandMissing(UnityFailed):
    """The Editor answered, but its Pipeline package has no such command, or not with these parameters."""


# ---------------------------------------------------------------------------- CLI transport


def unity_executable() -> Optional[str]:
    return os.environ.get("NODECANVAS_CLI_UNITY") or shutil.which("unity")


def find_value(obj, pred):
    """First value in a nested JSON structure for which ``pred(key, value)`` holds."""
    stack = deque([(None, obj)])
    while stack:
        k, v = stack.popleft()
        if pred(k, v):
            return v
        if isinstance(v, dict):
            stack.extend(v.items())
        elif isinstance(v, list):
            stack.extend((None, x) for x in v)
    return None


def _result(doc):
    """The value a command returned: bare on Pipeline 1.0 (``--result-only``), wrapped in envelopes before."""
    while isinstance(doc, dict):
        if "result" in doc:
            doc = doc["result"]
        elif isinstance(doc.get("data"), dict):
            doc = doc["data"]
        else:
            break
    return doc


def _error_code(doc) -> str:
    errors = doc.get("errors") if isinstance(doc, dict) else None
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        return str(errors[0].get("code") or "")
    return ""


def _messages(doc) -> str:
    errors = find_value(doc, lambda k, v: k == "errors" and isinstance(v, list) and v) or []
    texts = [e.get("message") or e.get("code") for e in errors if isinstance(e, dict)]
    for key in ("error", "errorDetails"):
        v = find_value(doc, lambda k, x: k == key and isinstance(x, str) and x)
        if v:
            texts.append(v)
    return "; ".join(str(t) for t in texts if t)


def _diagnostics(doc, text: str = "") -> List[str]:
    """Compile errors of the snippet: ``diagnostics`` objects (Pipeline < 1.0) or ``line L, col C: error …`` lines."""
    diags = find_value(doc, lambda k, v: k == "diagnostics" and isinstance(v, list) and v) or []
    out = []
    for d in diags:
        if isinstance(d, dict) and str(d.get("severity", "")).lower() == "error":
            out.append(f"line {d.get('line', '?')}: {d.get('message', '')}")
    if not out:
        out = [m.strip() for m in re.findall(r"line \d+, col \d+: [^\n;]*error[^\n]*", text)]
    if not out and "COMPILATION_ERROR" in text:
        out = [text.strip().splitlines()[-1]]
    return out


def pipeline_version(project: Path) -> Optional[Tuple[int, int, int]]:
    """Version of the project's com.unity.pipeline from its package lock (or manifest), if it names one."""
    for name in ("packages-lock.json", "manifest.json"):
        try:
            deps = json.loads((project / "Packages" / name).read_text(encoding="utf-8")).get("dependencies", {})
        except (OSError, ValueError, AttributeError):
            continue
        v = deps.get("com.unity.pipeline") if isinstance(deps, dict) else None
        if isinstance(v, dict):
            v = v.get("version")
        m = re.match(r"(\d+)\.(\d+)\.(\d+)", v) if isinstance(v, str) else None
        if m:
            return int(m.group(1)), int(m.group(2)), int(m.group(3))
    return None


def _status_rows(status) -> list:
    data = status.get("data") if isinstance(status, dict) else None
    if not isinstance(data, dict):
        return []
    rows = data.get("items") or data.get("instances") or []
    return rows if isinstance(rows, list) else []


def _compile_error_text(e) -> str:
    if not isinstance(e, dict):
        return str(e)
    where = str(e.get("file") or "")
    if where and e.get("line") is not None:
        where += f"({e.get('line')},{e.get('column', 1)})"
    text = " ".join(str(x) for x in (e.get("code"), e.get("message")) if x)
    return f"{where}: {text}" if where else text or str(e)


class Editor:
    def __init__(self, exe: str, project: Path, timeout: float):
        if not math.isfinite(timeout) or not 0 < timeout <= 2147483:
            raise UnityFailed("Unity timeout must be positive and fit a signed 32-bit millisecond interval")
        self.deadline = time.monotonic() + timeout
        self.exe = exe
        self.project = project
        self.timeout = timeout
        version = pipeline_version(project)
        # True: `eval_file` (Pipeline < 1.0); False: `script eval --file`; None: unknown, try the new form first
        self.legacy: Optional[bool] = None if version is None else version < EVAL_FILE_PIPELINE

    def remaining(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise UnityTimeout(f"Unity timeout after {self.timeout:g} s")
        return left

    def command(self, name: str, *args: str, timeout: Optional[float] = None):
        """Run ``unity command <name> <args>``; returns what the command returned (``_result`` unwraps it).

        ``name`` may hold the group (``"script eval"``). The CLI's own options go before ``args``, which may hold a
        ``--`` fence for the command's parameters."""
        t = math.ceil(min(self.remaining(), timeout or self.timeout))
        argv = [
            self.exe,
            "command",
            *name.split(),
            "--project-path",
            str(self.project),
            "--result-only",
            "--no-banner",
            "--non-interactive",
            "--timeout",
            str(t),
            "--caller",
            "plugin",
            "--skill",
            "nodecanvas-cli",
            *args,
        ]
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=min(self.remaining(), t))
        except FileNotFoundError as e:
            raise UnityUnavailable(f"cannot run {self.exe}: {e}") from e
        except subprocess.TimeoutExpired as e:
            raise UnityTimeout(f"unity command {name} timed out after {e.timeout:g} s") from e
        try:
            doc = json.loads(p.stdout) if p.stdout.strip() else None
        except ValueError:
            doc = p.stdout.strip()
        envelope_failed = isinstance(doc, dict) and doc.get("success") is False
        if p.returncode == 0 and not envelope_failed:
            return doc
        code = _error_code(doc)
        msg = _messages(doc) or (p.stderr.strip().splitlines() or [f"exit code {p.returncode}"])[-1]
        diags = _diagnostics(doc, msg + "\n" + p.stderr)
        if diags:
            raise UnityFailed("the verification snippet does not compile in this project: " + "; ".join(diags[:5]))
        if p.returncode == AWAITING_INPUT:
            raise UnityFailed(f"a dialog in the Editor waits for an answer ({DIALOG_HINT}): {msg}")
        if p.returncode == COMMAND_MISSING or code in ("REMOTE_COMMAND_NOT_FOUND", "INVALID_COMMAND_ARGS"):
            raise CommandMissing(msg)
        # A domain reload can interrupt an in-flight command. Unity CLI 1.4
        # reports this as exit 6, also used for exceptions inside the snippet.
        # Only a read-only snippet may be retried after an uncertain reply.
        if code in ("EDITOR_CONNECTION_LOST", "EDITOR_UNREACHABLE", "EDITOR_NOT_READY"):
            raise UnityUnavailable(msg, 17 if code == "EDITOR_NOT_READY" else 12)
        if p.returncode == BAD_ARGS:
            raise UnityFailed(f"the Unity CLI rejected the call (`unity upgrade` updates it): {msg}")
        if p.returncode == COMMAND_FAILED:
            raise UnityFailed(f"unity command {name} failed in the Editor: {msg}")
        raise UnityUnavailable(msg, p.returncode)

    def eval(self, code: str, timeout: Optional[float] = None):
        return _result(self.command("script eval", code, timeout=timeout))

    def eval_file(self, path: str, timeout: float):
        """Run a C# file in the Editor: ``script eval --file`` (Pipeline 1.0), else the older ``eval_file``."""
        if not self.legacy:
            try:
                return self.command(
                    "script eval", "--", "--file", path, "--timeout", str(max(1, math.ceil(timeout))), timeout=timeout
                )
            except CommandMissing as e:
                if self.legacy is False:
                    raise CommandMissing(
                        f"the project's com.unity.pipeline cannot run a C# file ({e}); "
                        "`unity pipeline upgrade` updates it"
                    ) from e
                self.legacy = True
        ms = str(max(1, math.ceil(timeout * 1000)))
        try:
            return self.command("script eval_file", path, ms, timeout=timeout)
        except CommandMissing:
            try:
                return self.command("eval_file", path, ms, timeout=timeout)
            except CommandMissing as e:
                raise CommandMissing(
                    f"the project's com.unity.pipeline has no command to run a C# file ({e}); "
                    "`unity pipeline upgrade` updates it"
                ) from e

    def _status(self, *args: str, timeout: float = 30) -> dict:
        """``unity status`` for this project; it reads the Editor's state without connecting to it."""
        argv = [self.exe, "status", "--project-path", str(self.project), *args, "--json", "--no-banner"]
        argv.append("--non-interactive")
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=min(self.remaining(), timeout))
            doc = json.loads(p.stdout) if p.stdout.strip() else {}
            return doc if isinstance(doc, dict) else {}
        except (OSError, subprocess.TimeoutExpired, UnityTimeout, ValueError):
            return {}

    def _editor_open(self, status: dict) -> bool:
        """The project has an Editor: listed by ``unity status`` or holding Unity's lock on the project."""
        count = find_value(status, lambda k, v: k == "count" and isinstance(v, int))
        return bool(_status_rows(status)) or bool(count) or (self.project / "Temp" / "UnityLockfile").exists()

    def connect(self, limit: float, log=None) -> None:
        """First contact. An Editor that is compiling or reloading scripts (right after `unity recompile`, say)
        drops its Pipeline connection for a while, which is not the same as no Editor at all: wait for that one."""
        deadline = min(self.deadline, time.monotonic() + limit)
        last: Optional[UnityUnavailable] = None
        while True:
            try:
                self.refresh()
                return
            except UnityTimeout as timeout:
                # A final retry may use up the remaining fraction of a second. Keep the
                # actionable reason returned by the Editor before the deadline.
                if last is not None:
                    raise UnityUnavailable(f"{last} ({timeout})", last.code) from timeout
                raise
            except UnityUnavailable as e:
                status = self._status()
                code = _error_code(status)
                errors = find_value(status, lambda k, v: k == "compileErrors" and isinstance(v, list) and v)
                if errors or code == "STATUS_SAFE_MODE":
                    texts = [_compile_error_text(x) for x in (errors or [])[:5]] or ["see the Editor log"]
                    raise UnityFailed("the Editor is in Safe Mode, scripts do not compile: " + "; ".join(texts)) from e
                if code.startswith("STATUS_BLOCKED_BY_DIALOG"):
                    dialogs = find_value(status, lambda k, v: k == "dialogs" and isinstance(v, list) and v) or []
                    titles = [str(d["title"]) for d in dialogs if isinstance(d, dict) and d.get("title")]
                    what = f" ({', '.join(titles)})" if titles else ""
                    raise UnityFailed(f"a dialog in the Editor waits for an answer{what}: {DIALOG_HINT}") from e
                pending = code == "STATUS_PIPELINE_LOAD_PENDING"
                listed = bool(_status_rows(status)) or bool(
                    find_value(status, lambda k, v: k == "count" and isinstance(v, int))
                )
                if not (self._editor_open(status) or pending) or time.monotonic() > deadline:
                    if pending:
                        raise UnityUnavailable(
                            f"{e}; the Editor has not loaded com.unity.pipeline yet "
                            "(restart it; Unity 6000.5.0 to 6000.5.2 cannot start the package)",
                            e.code,
                        ) from e
                    raise
                if last is not None and listed and e.code not in TRANSIENT:
                    raise  # it is there and ready, and this is not about being busy
                if log is not None and last is None:
                    log("the Editor is not answering yet (compiling or reloading scripts?), waiting…")
                last = e
                left = max(1, int(deadline - time.monotonic()))
                ready = self._status("--until-ready", "--timeout", str(left), timeout=left).get("success")
                # A ready Editor can still be reloading its Pipeline domain.
                time.sleep(min(0.1 if ready is True else 1.0, max(0, deadline - time.monotonic())))
                if time.monotonic() >= deadline:
                    raise

    def busy(self) -> bool:
        result = self.eval(BUSY, timeout=60)
        if result == "compilation-failed":
            # A running Pipeline can report ready while Unity still uses the previous assemblies.
            try:
                status = _result(self.command("script recompile_status", timeout=10))
            except (UnityFailed, UnityUnavailable):
                status = {}
            errors = status.get("errors") if isinstance(status, dict) else None
            details = [_compile_error_text(e) for e in errors[:5]] if isinstance(errors, list) else []
            raise UnityFailed("Unity script compilation failed: " + ("; ".join(details) or "see the Editor console"))
        if not isinstance(result, bool):
            raise UnityFailed("the Editor returned an invalid compilation status")
        return result

    def refresh(self) -> None:
        self.eval("AssetDatabase.Refresh(); " + BUSY, timeout=120)

    def wait_ready(self, limit: float, log=None) -> None:
        """Wait until the Editor is neither compiling nor importing; a domain reload drops the connection
        for a while, so failures after the first successful call count as "busy"."""
        deadline = min(self.deadline, time.monotonic() + limit)
        noted = False
        while True:
            try:
                if not self.busy():
                    return
            except UnityUnavailable:
                pass
            if time.monotonic() > deadline:
                raise UnityFailed(f"the Editor is still compiling or importing after {int(limit)} s")
            if log is not None and not noted:
                log("waiting for the Editor to finish compiling/importing…")
                noted = True
            time.sleep(min(1.0, self.remaining()))

    def run(self, code: str, log=None, *, retry: bool = True):
        """Use one overall deadline for compilation, script reloads and the snippet itself."""
        self.wait_ready(self.remaining(), log)
        with tempfile.TemporaryDirectory(prefix="nodecanvas_cli_") as directory:
            path = Path(directory) / "command.cs"
            path.write_text(code, encoding="utf-8")
            while True:
                try:
                    return self.eval_file(str(path), self.timeout)
                except UnityUnavailable as error:
                    if not retry or error.code not in TRANSIENT:
                        raise
                    self.wait_ready(self.remaining(), log)


def cs_string(s: str) -> str:
    """A C# string literal, escaping line breaks and other control characters."""
    return json.dumps(s, ensure_ascii=True)


Target = Tuple[str, str]


def target_of(slot: Slot) -> Target:
    return slot.path, (slot.anchor or "") if slot.bound else ""


class GraphSnapshot(NamedTuple):
    """JSON indices refer to this exact file's object table, even after an Editor reload."""

    text: str
    references: Tuple[Optional[str], ...]

    @classmethod
    def capture(cls, graph: Graph) -> GraphSnapshot:
        loaded = graph.loaded
        if loaded.file is None:
            raise UnityFailed(f"{loaded.slot.address} has no backing file")
        text = loaded.file.graph_json(loaded.slot)
        refs = tuple(None if ref.is_null else f"{ref.guid or ''}:{ref.file_id}" for ref in graph.refs)
        return cls(text, refs)


def cs_targets(targets: Iterable[Target]) -> str:
    return ", ".join(f"new string[] {{ {cs_string(path)}, {cs_string(anchor)} }}" for path, anchor in targets)


def cs_snapshots(values: Iterable[Optional[str]]) -> str:
    """Keep serialized graph text out of the C# source syntax."""
    return ", ".join(
        cs_string(base64.b64encode(value.encode("utf-8")).decode("ascii")) if value is not None else "null"
        for value in values
    )


def graph_parameters(targets: List[Target], snapshots: Optional[Dict[Target, GraphSnapshot]]) -> Dict[str, str]:
    """Keep every input array in request order, including empty tables and null slots."""
    ordered = [(snapshots or {}).get(t) for t in targets]

    def table(snapshot: Optional[GraphSnapshot]) -> str:
        if snapshot is None:
            return "null"
        keys = ", ".join(cs_string(key) if key is not None else "null" for key in snapshot.references)
        return "new string[] { " + keys + " }"

    return {
        "TARGETS": cs_targets(targets),
        "SNAPSHOTS": cs_snapshots(s.text if s is not None else None for s in ordered),
        "REFERENCE_KEYS": ", ".join(table(s) for s in ordered),
    }


def render_snippet(path: Path, **parameters: str) -> str:
    """Substitute templates once, so a path containing a placeholder is always literal."""
    template = path.read_text(encoding="utf-8")
    for key, resource in (("JSON_STRING", "unity_json.cs.txt"), ("GRAPH_SOURCE", "unity_graph.cs.txt")):
        block = Path(__file__).with_name(resource).read_text(encoding="utf-8").rstrip()
        template = template.replace(f"/*{key}*/", block)
    return re.sub(r"/\*([A-Z_]+)\*/", lambda m: parameters[m[1]], template)


def read_report(doc, marker: str, name: str) -> dict:
    """Unwrap both Pipeline result formats and validate the shared graph envelope."""

    def is_report(k, value):
        if isinstance(value, dict):
            return marker in value
        return isinstance(value, str) and value.lstrip().startswith("{") and marker in value

    found = find_value(doc, is_report)
    if found is None:
        raise UnityFailed(f"the Editor returned no {name} report")
    try:
        report = json.loads(found) if isinstance(found, str) else found
    except (ValueError, RecursionError) as error:
        raise UnityFailed(f"invalid {name} report: {error}") from error
    if not isinstance(report, dict) or type(report.get(marker)) is not int or report[marker] != 1:
        raise UnityFailed(f"unsupported {name} report version")
    if report.get("error"):
        raise UnityFailed(str(report["error"]))
    if "unity" in report and not isinstance(report["unity"], str):
        raise UnityFailed(f"invalid {name} report: Unity version")
    if not isinstance(report.get("graphs"), list):
        raise UnityFailed(f"invalid {name} report: expected a list of graphs")
    seen = set()
    for row in report["graphs"]:
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str) and row[k] for k in ("status", "path")):
            raise UnityFailed(f"invalid {name} report: missing status or path")
        anchor = row.get("anchor", "")
        if not isinstance(anchor, str) or (row["path"], anchor) in seen:
            raise UnityFailed(f"invalid {name} report: duplicate or invalid graph address")
        seen.add((row["path"], anchor))
    return report
