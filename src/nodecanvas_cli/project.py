"""Unity project discovery: root lookup, GUID map, graph container scan, mtime cache."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional

from . import __version__
from .errors import NodeCanvasCliError

GRAPH_MARKERS = (b"_serializedGraph:", b"_boundGraphSerialization:")
_GRAPH_RE = re.compile(rb"^ +(?:_serializedGraph|_boundGraphSerialization): +[^ \t\r\n]", re.M)
CONTAINER_SUFFIXES = (".asset", ".prefab", ".unity")
_GUID_RE = re.compile(rb"^guid: ([0-9a-f]{32})", re.M)


class ProjectError(NodeCanvasCliError):
    pass


def find_project_root(start: Optional[Path] = None) -> Path:
    cur = (start or Path.cwd()).resolve()
    for p in [cur, *cur.parents]:
        if (p / "Assets").is_dir() and (p / "ProjectSettings").is_dir():
            return p
    raise ProjectError(f"no Unity project (Assets/ + ProjectSettings/) found at or above {cur}")


class Cache:
    """Per-project JSON cache keyed by path, invalidated by times and size."""

    def __init__(self, root: Path, name: str):
        base = os.environ.get("NODECANVAS_CLI_CACHE_DIR") or os.path.join(
            os.environ.get("XDG_CACHE_HOME") or os.path.join(Path.home(), ".cache"), "nodecanvas-cli"
        )
        digest = hashlib.sha1(str(root).encode()).hexdigest()[:16]
        self.path = Path(base) / digest / f"{name}.json"
        self.data: Dict[str, Any] = {}
        self.dirty = False
        self.enabled = not os.environ.get("NODECANVAS_CLI_NO_CACHE")
        if not self.enabled:
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("version") == __version__ and isinstance(raw.get("entries"), dict):
                self.data = raw["entries"]
        except (OSError, ValueError, RecursionError):
            pass

    def get(self, key: str, stat: os.stat_result):
        entry = self.data.get(key)
        if isinstance(entry, list) and len(entry) == 4 and entry[:3] == file_stamp(stat):
            return entry[3]
        return None

    def put(self, key: str, stat: os.stat_result, value) -> None:
        self.data[key] = [*file_stamp(stat), value]
        self.dirty = True

    def prune(self, keep: Iterable[str]) -> None:
        keep = set(keep)
        for k in list(self.data):
            if k not in keep:
                del self.data[k]
                self.dirty = True

    def save(self) -> None:
        if not self.dirty or not self.enabled:
            return
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Independent CLI/MCP processes must never truncate each other's staging file.
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False, mode="w", encoding="utf-8") as stream:
                tmp = Path(stream.name)
                json.dump({"version": __version__, "entries": self.data}, stream, separators=(",", ":"))
            tmp.replace(self.path)
            self.dirty = False
        except OSError:
            pass  # The cache is optional.
        finally:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass


def file_stamp(stat: os.stat_result) -> List[int]:
    return [stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size]


class ScanProblem(NamedTuple):
    code: str
    message: str


def _walk(root: Path, top: str, suffixes, on_error: Callable[[OSError], None]) -> Iterable[Path]:
    base = root / top
    if not base.is_dir():
        return
    visited = set()
    for dirpath, dirnames, filenames in os.walk(base, followlinks=True, onerror=on_error):
        directory = os.stat(dirpath)
        identity = (directory.st_dev, directory.st_ino)
        if identity in visited:
            dirnames.clear()
            continue
        visited.add(identity)
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and not d.endswith("~"))
        for f in sorted(filenames):
            if f.endswith(suffixes):
                yield Path(dirpath) / f


def _search_tops(root: Path) -> List[str]:
    tops = ["Assets"]
    pk = root / "Packages"
    if pk.is_dir():
        tops += [f"Packages/{d.name}" for d in sorted(pk.iterdir()) if d.is_dir() and not d.name.startswith(".")]
    return tops


class Project:
    def __init__(self, root: Path):
        self.root = root
        self.problems: Dict[str, ScanProblem] = {}
        self._guid_to_path: Optional[Dict[str, str]] = None
        self._guid_conflicts: Dict[str, List[str]] = {}
        self._containers: Optional[List[str]] = None

    def invalidate(self) -> None:
        self._guid_to_path = None
        self._guid_conflicts.clear()
        self._containers = None

    def resolve_path(self, path: str) -> Path:
        """Use the caller's directory inside this project and the project root otherwise."""
        cwd = Path.cwd().resolve()
        base = cwd if cwd.is_relative_to(self.root) else self.root
        return base / path

    def require_relative(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.root).as_posix()
        except ValueError as e:
            raise ProjectError(f"{path} is outside the Unity project") from e

    def rel(self, p: Path) -> str:
        try:
            return p.resolve().relative_to(self.root).as_posix()
        except ValueError:
            return p.as_posix()

    def abs(self, rel: str) -> Path:
        return self.root / rel

    def record_problem(self, address: str, error: Exception, code: str = "unreadable-file") -> None:
        self.problems[address] = ScanProblem(code, str(error).removeprefix(address + ": "))

    def iter_files(self, suffixes) -> Iterable[Path]:
        def on_error(error: OSError) -> None:
            rel = self.rel(Path(error.filename)) if error.filename else "(project)"
            self.record_problem(rel, error, "unreadable-directory")

        for top in _search_tops(self.root):
            yield from _walk(self.root, top, suffixes, on_error)

    @property
    def guid_to_path(self) -> Dict[str, str]:
        if self._guid_to_path is None:
            cache = Cache(self.root, "guids")
            result: Dict[str, str] = {}
            seen = []
            for meta in self.iter_files((".meta",)):
                key = self.rel(meta)
                seen.append(key)
                st = meta.stat()
                guid = cache.get(key, st)
                if not isinstance(guid, str):
                    with open(meta, "rb") as fh:
                        m = _GUID_RE.search(fh.read(512))
                    guid = m.group(1).decode() if m else ""
                    cache.put(key, st, guid)
                if guid:
                    asset = key[:-5]
                    if guid in self._guid_conflicts:
                        self._guid_conflicts[guid].append(asset)
                    elif guid in result and result[guid] != asset:
                        self._guid_conflicts[guid] = [result.pop(guid), asset]
                    else:
                        result[guid] = asset
            cache.prune(seen)
            cache.save()
            self._guid_to_path = result
        return self._guid_to_path

    @property
    def guid_conflicts(self) -> Dict[str, List[str]]:
        if self._guid_to_path is None:
            _ = self.guid_to_path
        return self._guid_conflicts

    def path_to_guid(self, rel: str) -> Optional[str]:
        meta = self.abs(rel + ".meta")
        try:
            m = _GUID_RE.search(meta.read_bytes()[:512])
        except OSError:
            return None
        guid = m.group(1).decode() if m else None
        return guid if guid and guid not in self.guid_conflicts else None

    def matching_containers(self, cache_name: str, matches: Callable[[bytes], bool]) -> List[str]:
        """Filter Unity files without caching a transient read failure as a negative result."""
        cache = Cache(self.root, cache_name)
        found, seen = [], []
        for path in self.iter_files(CONTAINER_SUFFIXES):
            key = self.rel(path)
            seen.append(key)
            try:
                st = path.stat()
                has = cache.get(key, st)
                if not isinstance(has, bool):
                    has = matches(path.read_bytes())
                    cache.put(key, st, has)
                if has:
                    found.append(key)
            except OSError as error:
                self.record_problem(key, error)
        cache.prune(seen)
        cache.save()
        return sorted(found)

    @property
    def containers(self) -> List[str]:
        """Project-relative paths of files that hold at least one serialized graph."""
        if self._containers is None:
            self._containers = self.matching_containers(
                "containers-v2",
                lambda data: any(m in data for m in GRAPH_MARKERS) and _GRAPH_RE.search(data) is not None,
            )
        return self._containers
