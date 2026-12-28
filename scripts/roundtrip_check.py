#!/usr/bin/env python3
"""Check byte-for-byte round trips in memory. Never write project files."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from nodecanvas_cli.container import UnityFile
from nodecanvas_cli.project import Project, find_project_root

proj = Project(find_project_root(pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else None))
ok = total = 0
for rel in proj.containers:
    f = UnityFile(proj.abs(rel), rel)
    original = f.original
    slots = f.slots()
    for slot in reversed(slots):
        total += 1
        g = f.load(slot)
        f.store(g)
    actual = f.to_bytes()
    if actual == original:
        ok += len(slots)
    else:
        offset = next((i for i, (a, b) in enumerate(zip(original, actual)) if a != b), min(len(original), len(actual)))
        print(f"{rel}: first difference at byte {offset} (expected {len(original)} bytes, got {len(actual)})")
print(f"{ok}/{total} graphs round-trip identically")
for address, problem in proj.problems.items():
    print(f"{address}: {problem.message}", file=sys.stderr)
sys.exit(0 if ok == total and not proj.problems else 1)
