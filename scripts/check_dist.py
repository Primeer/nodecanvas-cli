"""Verify the public file set before publishing a source distribution and its wheel."""

import argparse
import tarfile
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "nodecanvas_cli"
PUBLIC = {
    "README.md",
    "LICENSE",
    "CHANGELOG.md",
    "pyproject.toml",
    "PKG-INFO",
    ".claude-plugin/icon.png",
    ".claude-plugin/marketplace.json",
    ".claude-plugin/plugin.json",
    "bin/nodecanvas-cli",
    "skills/nodecanvas-cli/SKILL.md",
    "skills/nodecanvas-cli/scripts/nodecanvas-cli",
    "tests/conftest.py",
    "tests/fixtures/generate.py",
    "tests/fixtures/project/ProjectSettings/ProjectVersion.txt",
}
PATTERNS = ("scripts/*.py", "skills/nodecanvas-cli/references/*.md", "tests/test_*.py", "tests/snapshots/*.txt")
UNITY_FILES = {".cs", ".asset", ".prefab", ".unity", ".meta"}
WHEEL_METADATA = {"METADATA", "WHEEL", "RECORD", "entry_points.txt", "licenses/LICENSE"}


def runtime_files() -> set[str]:
    package = ROOT / "src" / PACKAGE
    return {
        f"{PACKAGE}/{p.name}"
        for p in package.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.name.endswith((".py", ".cs.txt"))
    } | {f"{PACKAGE}/notation.txt"}


def source_files(runtime: set[str]) -> set[str]:
    sources = PUBLIC | {f"src/{path}" for path in runtime}
    for pattern in PATTERNS:
        sources.update(p.relative_to(ROOT).as_posix() for p in ROOT.glob(pattern) if not p.name.startswith("."))
    for path in (ROOT / "tests/fixtures/project/Assets").rglob("*"):
        rel = path.relative_to(ROOT)
        if path.is_file() and path.suffix in UNITY_FILES and not any(part.startswith(".") for part in rel.parts):
            sources.add(rel.as_posix())
    return sources


def check(directory: Path) -> None:
    archives = list(directory.glob("*.tar.gz"))
    wheels = list(directory.glob("*.whl"))
    if len(archives) != 1 or len(wheels) != 1:
        raise SystemExit("expected one source archive and one wheel")
    package_files = runtime_files()
    required = source_files(package_files)
    root = archives[0].name.removesuffix(".tar.gz")
    with tarfile.open(archives[0]) as archive:
        sources = set()
        for member in archive:
            path = PurePosixPath(member.name)
            if not path.parts or path.parts[0] != root or ".." in path.parts:
                raise SystemExit(f"unexpected archive member {path}")
            if member.isdir():
                continue
            relative = "/".join(path.parts[1:])
            if not member.isfile() or relative in sources or (relative not in required and relative != ".gitignore"):
                raise SystemExit(f"unexpected source distribution file {path}")
            sources.add(relative)
    if required - sources:
        raise SystemExit(f"missing from source archive: {sorted(required - sources)}")
    with zipfile.ZipFile(wheels[0]) as wheel:
        files = [name for name in wheel.namelist() if not name.endswith("/")]
    expected = package_files | {f"{root}.dist-info/{name}" for name in WHEEL_METADATA}
    if len(files) != len(set(files)):
        raise SystemExit("duplicate wheel files")
    if set(files) != expected:
        raise SystemExit(f"unexpected or missing wheel files: {sorted(set(files) ^ expected)}")
    print(f"Distribution contents OK ({len(sources)} source files, {len(package_files)} runtime files)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", nargs="?", type=Path, default=Path("dist"))
    check(parser.parse_args().directory)
