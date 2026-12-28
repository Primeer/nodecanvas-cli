"""The release gate must reject unexpected data even inside public directories."""

import runpy
import tarfile
import zipfile
from pathlib import Path

import pytest

DIST = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/check_dist.py"))
PACKAGE = "nodecanvas_cli-1.2.3"


def archives(directory, *, extra_source=None, extra_wheel=None, omit=None):
    runtime = DIST["runtime_files"]()
    sources = DIST["source_files"](runtime)
    if extra_source:
        sources.add(extra_source)
    sources.discard(omit)
    with tarfile.open(directory / f"{PACKAGE}.tar.gz", "w:gz") as archive:
        for path in sorted(sources):
            archive.addfile(tarfile.TarInfo(f"{PACKAGE}/{path}"))
    with zipfile.ZipFile(directory / f"{PACKAGE}-py3-none-any.whl", "w") as wheel:
        for path in sorted(runtime):
            wheel.writestr(path, b"")
        for path in sorted(DIST["WHEEL_METADATA"]):
            wheel.writestr(f"{PACKAGE}.dist-info/{path}", b"")
        if extra_wheel:
            wheel.writestr(extra_wheel, b"")


def test_release_accepts_only_public_files(tmp_path):
    archives(tmp_path)
    DIST["check"](tmp_path)


@pytest.mark.parametrize(
    "source", [".beads/dolt/db", ".codex/config.toml", "tests/fixtures/project/Library/Local.db", "src/.env"]
)
def test_release_rejects_local_files_in_sdist(tmp_path, source):
    archives(tmp_path, extra_source=source)
    with pytest.raises(SystemExit, match="unexpected source distribution file"):
        DIST["check"](tmp_path)


def test_release_rejects_private_wheel_metadata(tmp_path):
    archives(tmp_path, extra_wheel=f"{PACKAGE}.dist-info/local.json")
    with pytest.raises(SystemExit, match="unexpected or missing wheel files"):
        DIST["check"](tmp_path)


def test_release_requires_unity_resources(tmp_path):
    archives(tmp_path, omit="src/nodecanvas_cli/unity_json.cs.txt")
    with pytest.raises(SystemExit, match="missing from source archive"):
        DIST["check"](tmp_path)
