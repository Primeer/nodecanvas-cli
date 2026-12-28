import asyncio
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_notation_is_shared_with_the_skill():
    from nodecanvas_cli.mcp_server import INSTRUCTIONS, NOTATION

    assert NOTATION in (ROOT / "skills/nodecanvas-cli/SKILL.md").read_text(encoding="utf-8")
    assert NOTATION in INSTRUCTIONS


def test_run_cli_reports_exit_code(project):
    from nodecanvas_cli.mcp_server import run_cli

    assert "Bot_BT  [BT, repeat]" in run_cli(str(project), ["show", "Bot_BT"])
    out = run_cli(str(project), ["show", "nope"])
    assert "no graph matches" in out and "(exit code 1)" in out


def test_run_cli_is_thread_safe(project):
    import sys
    from concurrent.futures import ThreadPoolExecutor

    from nodecanvas_cli.mcp_server import run_cli

    expected = {a: run_cli(str(project), [a, "Bot_BT"]) for a in ("show", "vars")}
    stdout = sys.stdout
    with ThreadPoolExecutor(6) as pool:
        jobs = [(a, pool.submit(run_cli, str(project), [a, "Bot_BT"])) for _ in range(5) for a in expected]
        assert all(f.result() == expected[a] for a, f in jobs)
    assert sys.stdout is stdout


def _text(result) -> str:
    return "".join(c.text for c in result.content if getattr(c, "type", "") == "text")


def test_mcp_tools_in_memory(project):
    pytest.importorskip("mcp")
    from mcp import Client

    from nodecanvas_cli.mcp_server import build_server

    server = build_server(str(project))
    before = (project / "Assets/Graphs/Bot_BT.asset").read_bytes()

    async def go():
        async with Client(server, raise_exceptions=True) as c:
            tools = {t.name for t in (await c.list_tools()).tools}
            expected = {"list_graphs", "show", "apply", "layout", "lint", "refactor_rename_member", "why", "owners"}
            assert expected <= tools
            out = _text(await c.call_tool("list_graphs", {}))
            assert "Assets/Graphs/Bot_BT.asset" in out
            out = _text(await c.call_tool("show", {"graph": "Bot_BT"}))
            assert "#5 @Self.Attack($Target)" in out
            ops = [{"op": "set", "node": "9", "path": "_comment", "value": "via mcp"}]
            out = _text(await c.call_tool("apply", {"graph": "Bot_BT", "ops": ops}))
            assert "dry run: nothing written" in out and "via mcp" in out
            assert (project / "Assets/Graphs/Bot_BT.asset").read_bytes() == before
            out = _text(await c.call_tool("apply", {"graph": "Bot_BT", "ops": ops, "dry_run": False}))
            assert "saved Assets/Graphs/Bot_BT.asset" in out
            assert "via mcp" in _text(await c.call_tool("show", {"graph": "Bot_BT"}))
            args = {"path": "Assets/Graphs/M_BT.asset", "kind": "bt", "source": "Bot_BT:4", "private_vars": ["Cool *"]}
            out = _text(await c.call_tool("new_graph", {**args, "dry_run": False}))
            head = _text(await c.call_tool("show", {"graph": "M_BT"})).splitlines()[1] + "  "
            assert "Cool time:float  " in head and "Target:Unit(pub)" in head, out
            renames = ["Bot.Attack=Strike", "Bot.speed=moveSpeed"]
            out = _text(await c.call_tool("refactor_rename_member", {"renames": renames}))
            assert "Bot.speed → moveSpeed: 1 change(s)" in out
            assert "dry run: 3 change(s) in 3 graph(s)" in out  # M_BT is a copy of Bot_BT

    asyncio.run(go())


def test_mcp_command_without_sdk(ncg, monkeypatch):
    import builtins

    real = builtins.__import__

    def fake(name, *a, **k):
        if name == "mcp.server" or name.startswith("mcp"):
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", fake)
    code, _, err = ncg("mcp")
    assert code == 2 and "nodecanvas-cli[mcp]" in err


def test_mcp_verify_treats_graph_names_as_data(project, monkeypatch):
    pytest.importorskip("mcp")
    from mcp import Client

    from nodecanvas_cli import verify
    from nodecanvas_cli.mcp_server import build_server

    calls = []

    def capture(ws, args):
        calls.append((args.graphs, args.kind, args.changed, args.resave))
        return 0

    monkeypatch.setattr(verify, "cmd_verify", capture)
    server = build_server(str(project))

    async def go():
        async with Client(server, raise_exceptions=True) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert tools["verify_unity"].annotations.read_only_hint
            assert tools["apply"].annotations.destructive_hint
            await client.call_tool("verify_unity", {"graphs": ["Bot_BT", "--resave"], "kind": "bt"})
            await client.call_tool("verify_unity", {"changed": True})
            out = _text(await client.call_tool("show", {"graph": "Bot_BT", "expand": True, "expand_depth": 0}))
            assert "Sub_BT  [BT" not in out and "#8 SubTree" in out

    asyncio.run(go())
    assert calls == [(["Bot_BT", "--resave"], "bt", False, False), ([], None, True, False)]


def test_all_mcp_tools_use_the_shared_parser_and_default_to_preview(project, monkeypatch):
    pytest.importorskip("mcp")
    from mcp import Client

    from nodecanvas_cli import commands
    from nodecanvas_cli.mcp_server import build_server

    calls = []

    def capture(args):
        calls.append(args)
        return 0

    monkeypatch.setattr(commands, "execute", capture)
    server = build_server(str(project))
    cases = {
        "list_graphs": {"kind": "bt"},
        "show": {"graph": "--brief", "kind": "dt"},
        "node": {"graph": "Bot_BT", "ids": ["2", "4"]},
        "vars": {"graph": "Sub_BT"},
        "refs": {"query": "Bot.Attack"},
        "lint": {"graphs": ["Bot_BT", "--changed"]},
        "types": {"query": "Bot"},
        "members": {"type": "Bot", "query": "Attack"},
        "diff": {"graph": "Bot_BT"},
        "why": {"graph": "Bot_BT", "node": "5"},
        "paths": {"graph": "Bot_BT", "to": "Bot.Attack"},
        "stats": {"graph": "Bot_BT"},
        "owners": {"graph": "Bot_BT"},
        "blackboards": {},
        "apply": {"graph": "Bot_BT", "ops": []},
        "refactor_rename_member": {"renames": ["--file=example"]},
        "refactor_rename_type": {"old": "Demo.Old", "new": "Demo.New"},
        "refactor_retarget": {"target": "Bot.Attack", "to": "Unit"},
        "new_graph": {"path": "Assets/X.asset", "kind": "bt", "variables": ["Name:string"]},
        "extract": {"graph": "Bot_BT", "node": "4", "path": "Assets/X.asset"},
        "inline": {"graph": "Bot_BT", "node": "8"},
        "copy": {"src": "Bot_BT", "node": "4", "dst": ".", "parent": "0"},
        "verify_unity": {"graphs": ["--resave"]},
        "layout": {"graph": "Bot_BT"},
    }

    async def go():
        async with Client(server, raise_exceptions=True) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert set(tools) == set(cases)
            for name, values in cases.items():
                previous = len(calls)
                out = _text(await client.call_tool(name, values))
                assert len(calls) == previous + 1, (name, out)
                args = calls[-1]
                assert args.project == project
                if not tools[name].annotations.read_only_hint:
                    assert args.dry_run, name
                if name == "lint":
                    assert args.graphs == values["graphs"] and not args.changed
                if name == "show":
                    assert args.graph == values["graph"]
                if name == "refactor_rename_member":
                    assert args.renames == values["renames"] and args.file is None
                if name == "verify_unity":
                    assert args.graphs == values["graphs"] and not args.resave

    asyncio.run(go())
