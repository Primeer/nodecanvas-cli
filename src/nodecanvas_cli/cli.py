"""Terminal entry point. Only the terminal can start a new MCP server."""

from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from . import commands, mcp_server


def build_parser() -> argparse.ArgumentParser:
    return commands.build_parser(mcp_server.register)


def main(argv: Optional[List[str]] = None) -> int:
    return commands.execute(build_parser().parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
