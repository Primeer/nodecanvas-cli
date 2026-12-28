"""Staged writes for project files. A rename is atomic for one file, not a whole batch."""

from __future__ import annotations

import os
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional
from uuid import uuid4

from .errors import NodeCanvasCliError


class WriteConflict(NodeCanvasCliError):
    """The caller no longer has the version of the file it edited."""


@dataclass(frozen=True)
class Change:
    path: Path
    content: bytes
    expected: Optional[bytes] = None  # None means create only

    def check(self) -> None:
        if self.path.is_symlink():
            raise WriteConflict(f"{self.path}: refusing to replace a symbolic link")
        if self.expected is None:
            if self.path.exists():
                raise WriteConflict(f"{self.path} already exists")
        elif not self.path.exists() or self.path.read_bytes() != self.expected:
            raise WriteConflict(f"{self.path} changed on disk; reload before saving")

    def install(self, staged: Path) -> None:
        if self.expected is None:
            # Atomic create-if-absent, including when Unity generated a .meta during staging.
            os.link(staged, self.path)
        else:
            staged.replace(self.path)


def _stage(path: Path, content: bytes, cleanup: ExitStack) -> Path:
    tmp = path.with_name(f".nodecanvas-{uuid4().hex}.tmp")
    with tmp.open("xb") as stream:
        cleanup.callback(tmp.unlink, missing_ok=True)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    if path.is_file():
        tmp.chmod(stat.S_IMODE(path.stat().st_mode))
    return tmp


def commit(changes: Iterable[Change]) -> None:
    """Validate and stage everything before replacing files. On failure restore completed writes.

    Never roll back over a subsequent external edit. Files are staged alongside their
    destinations so replacements stay on the same filesystem.
    """
    batch = list(changes)
    seen = set()
    for change in batch:
        key = change.path.resolve()
        if key in seen:
            raise WriteConflict(f"duplicate output path: {change.path}")
        seen.add(key)
        change.check()

    with ExitStack() as cleanup:
        pending = []
        for change in batch:
            if change.expected == change.content:
                continue
            change.path.parent.mkdir(parents=True, exist_ok=True)
            staged = _stage(change.path, change.content, cleanup)
            pending.append((change, staged))
        installed = []
        try:
            for change, staged in pending:
                change.check()
                change.install(staged)
                installed.append(change)
        except (OSError, WriteConflict) as error:
            failures = []
            for change in reversed(installed):
                try:
                    Change(change.path, b"", change.content).check()
                    if change.expected is None:
                        change.path.unlink()
                    else:
                        _stage(change.path, change.expected, cleanup).replace(change.path)
                except (OSError, WriteConflict) as failure:
                    failures.append(f"{change.path}: {failure}")
            if failures:
                raise WriteConflict(f"{error}; rollback failed for " + ", ".join(failures)) from error
            raise
