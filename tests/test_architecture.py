"""Guard module boundaries including deferred imports and the optional MCP adapter."""

import ast
from graphlib import TopologicalSorter
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src/nodecanvas_cli"


def test_modules_are_acyclic_and_use_public_imports():
    modules = {path.stem: path for path in SOURCE.glob("*.py")}
    imports = {name: set() for name in modules}
    for name, path in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            if node.level != 1 and not (node.module or "").startswith("nodecanvas_cli"):
                continue
            source = (node.module or "").removeprefix("nodecanvas_cli").lstrip(".")
            for entry in node.names:
                assert not entry.name.startswith("_") or entry.name.endswith("__"), (name, entry.name)
                dependency = (source or entry.name).split(".")[0]
                if dependency in modules:
                    imports[name].add(dependency)
    assert set(TopologicalSorter(imports).static_order()) == set(modules)
