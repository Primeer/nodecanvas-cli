"""Measure cold and warm refs on a disposable project with 500 synthetic graphs."""

import argparse
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--graphs", type=int, default=500)
    parser.add_argument("--runs", type=int, default=5)
    args = parser.parse_args()
    if args.graphs < 7 or args.runs < 1:
        parser.error("use at least 7 graphs and one warm run")
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        project = tmp / "project"
        shutil.copytree(ROOT / "tests/fixtures/project", project)
        graphs = project / "Assets/Graphs"
        for i in range(args.graphs - 7):
            path = graphs / f"Sample_{i:05}.asset"
            shutil.copyfile(graphs / "Bot_BT.asset", path)
            path.with_suffix(".asset.meta").write_text(f"guid: {i + 1:032x}\n")
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), NODECANVAS_CLI_CACHE_DIR=str(tmp / "cache"))
        env.pop("NODECANVAS_CLI_NO_CACHE", None)
        times = []
        previous = None
        for _ in range(args.runs + 1):
            start = time.perf_counter()
            output = subprocess.check_output(
                [sys.executable, "-m", "nodecanvas_cli", "refs", "Bot.Attack"], cwd=project, env=env
            )
            times.append(time.perf_counter() - start)
            if output.count(b"member Bot.Attack") != args.graphs - 6 or previous is not None and output != previous:
                raise RuntimeError("wrong or inconsistent references")
            previous = output
        print(
            f"{args.graphs} graphs, cold {times[0]:.3f}s, "
            f"median of {args.runs} warm runs {statistics.median(times[1:]):.3f}s"
        )


if __name__ == "__main__":
    main()
