"""Optional per-project settings from ``nodecanvas-cli.json`` in the Unity project root."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import FrozenSet, Optional

from . import fsjson
from .errors import NodeCanvasCliError

CONFIG_NAME = "nodecanvas-cli.json"
SIZING_MODES = ("content", "fixed")


class ConfigError(NodeCanvasCliError):
    pass


@dataclass(init=False)
class Layout:
    """Content gaps are clear space between node edges. Fixed gaps are point distances."""

    grid: float
    sizing: str
    level_gap: float
    sibling_gap: float
    char_width: Optional[float]

    def __init__(
        self,
        grid: float = 20.0,
        sizing: str = "content",
        level_gap: Optional[float] = None,
        sibling_gap: Optional[float] = None,
        char_width: Optional[float] = None,
    ):
        self.grid = grid
        self.sizing = sizing
        fixed = sizing == "fixed"
        self.level_gap = level_gap if level_gap is not None else (200.0 if fixed else 100.0)
        self.sibling_gap = sibling_gap if sibling_gap is not None else (300.0 if fixed else 60.0)
        self.char_width = char_width


@dataclass
class Scaffold:
    comments: bool = True  # TODO comments in generated method bodies
    indent: str = ""  # "" = detect from neighbouring .cs files (default 4 spaces)


@dataclass
class Config:
    layout: Layout
    scaffold: Scaffold = field(default_factory=Scaffold)
    runtime_owners: FrozenSet[str] = frozenset()


def load(root: Path) -> Config:
    path = root / CONFIG_NAME
    layout = {}
    scaffold = Scaffold()
    runtime_owners: FrozenSet[str] = frozenset()
    if path.exists():
        try:
            raw = fsjson.load_input(path.read_text(encoding="utf-8-sig"))
        except (ValueError, RecursionError) as e:
            raise ConfigError(f"{path}: invalid JSON: {e}") from e
        if not isinstance(raw, dict):
            raise ConfigError(f"{path}: expected a JSON object")
        for section in ("layout", "scaffold", "owners"):
            if not isinstance(raw.get(section, {}), dict):
                raise ConfigError(f"{path}: {section} must be an object")
        owners = raw.get("owners", {})
        if set(owners) - {"assigned_at_runtime"}:
            raise ConfigError(f"{path}: unknown owners setting")
        addresses = owners.get("assigned_at_runtime", [])
        if not isinstance(addresses, list) or any(not isinstance(a, str) or not a.strip() for a in addresses):
            raise ConfigError(f"{path}: owners.assigned_at_runtime must be a list of owner addresses")
        runtime_owners = frozenset(addresses)
        for k, v in (raw.get("layout") or {}).items():
            if k == "sizing":
                if v not in SIZING_MODES:
                    raise ConfigError(f"{path}: layout.sizing must be one of {', '.join(SIZING_MODES)}")
                layout[k] = v
                continue
            if k not in {f.name for f in fields(Layout)}:
                raise ConfigError(f"{path}: unknown layout setting {k!r}")
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= sys.float_info.max:
                raise ConfigError(f"{path}: layout.{k} must be a positive number")
            layout[k] = float(v)
        for k, v in (raw.get("scaffold") or {}).items():
            if k == "comments" and isinstance(v, bool):
                scaffold.comments = v
            elif k == "indent" and type(v) is int and 0 <= v <= 64:
                scaffold.indent = " " * v
            elif k == "indent" and isinstance(v, str) and not v.strip(" \t"):
                scaffold.indent = v
            else:
                raise ConfigError(f"{path}: bad scaffold setting {k!r}")
    return Config(Layout(**layout), scaffold, runtime_owners)
