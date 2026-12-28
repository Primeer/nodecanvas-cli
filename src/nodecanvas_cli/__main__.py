"""Entry point for both `python -m nodecanvas_cli` and the bundled launchers."""

import sys
from pathlib import Path

if not __package__:
    # A direct script path keeps the Unity project's working directory off the import path.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nodecanvas_cli.cli import main

sys.exit(main())
