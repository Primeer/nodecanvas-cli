import copy
import json

from nodecanvas_cli.build import Builder
from nodecanvas_cli.spec import Speccer
from nodecanvas_cli.workspace import Workspace


def strip(node):
    return {k: v for k, v in node.items() if k not in ("_position", "$id")}


def test_concrete_action_list_round_trips_without_explicit_type(project):
    from nodecanvas_cli.nodesize import NodeSizer

    ws = Workspace(project)
    graph = ws.graph("Bot_FSM")
    wait = {"$type": "NodeCanvas.Tasks.Actions.Wait", "waitTime": {"_value": 1.25}}
    node = {
        "$type": "NodeCanvas.StateMachines.ActionState",
        "_actionList": {"executionMode": 1, "actions": [wait, wait]},
    }
    original = copy.deepcopy(node)
    renderer = ws.renderer(graph)
    assert "[wait 1.25s | wait 1.25s]" in renderer.node_label(node)
    sizer = NodeSizer(graph, renderer)
    explicit = dict(node, _actionList={"$type": "NodeCanvas.Framework.ActionList", **node["_actionList"]})
    assert sizer.size(node) == sizer.size(explicit)
    assert sizer.summary(explicit["_actionList"]).startswith("<b>(In Parallel)</b>")
    spec = Speccer(ws, graph).node(node)
    assert spec["_actionList"]["executionMode"] == "ActionsRunInParallel"
    assert Builder(ws, graph).node(spec) == original
    assert node == original


def test_spec_rebuilds_every_fixture_node(project, monkeypatch):
    monkeypatch.chdir(project)
    ws = Workspace()
    checked = 0
    for g in ws.all_graphs():
        sp, b = Speccer(ws, g), Builder(ws, g)
        refs_before = list(g.refs)
        for n in g.nodes:
            spec = sp.node(n)
            # unresolvable variables stay raw: $Ghost (Broken_BT), $World/Panic (no such GlobalBlackboard)
            assert g.name == "Broken_BT" or "World/Panic" in json.dumps(spec) or "raw" not in json.dumps(spec), (
                g.name,
                spec,
            )
            rebuilt = b.node(copy.deepcopy(spec))
            assert json.dumps(strip(rebuilt)) == json.dumps(strip(n)), (g.name, spec)
            checked += 1
        assert g.refs == refs_before
    assert checked >= 30


def test_node_command_prints_spec_and_raw(ncg):
    _, out, _ = ncg("node", "Bot_BT", "8")
    assert out.startswith(
        '#8 {"$type": "SubTree", "_subTree": "Sub_BT", "map": {"Self": "<-$Self", "Alert": "->$Alert"}}'
    )
    _, out, _ = ncg("node", "Bot_BT", "0")
    assert "→ #1, #2, #9 [off]" in out
    _, out, _ = ncg("node", "Bot_BT", "4", "--raw")
    assert json.loads(out)["4"]["node"]["coolDownTime"]["_name"] == "Cool time"


def test_spec_keeps_clip_reference_even_when_its_name_matches_a_graph(project):
    from nodecanvas_cli.container import ObjectRef

    clip = project / "Assets/Sub_BT.wav"
    clip.write_bytes(b"")
    clip.with_suffix(".wav.meta").write_text("guid: " + "c" * 32 + "\n")
    ws = Workspace(project)
    g = ws.graph("Talk_DT")
    n = g.nodes[0]
    audio = ObjectRef(8300000, "c" * 32, 3)
    index = g.ref_index(audio)
    n["statement"]["_audio"] = index
    spec = Speccer(ws, g).node(n)
    assert spec["statement"]["_audio"] == {"raw": index}
    assert Builder(ws, g).node(spec) == strip(n)
    assert g.refs == [ObjectRef(0), audio]


def test_spec_uses_path_for_ambiguous_subgraph(project):
    other = project / "Assets/Sub_BT.asset"
    other.write_bytes((project / "Assets/Graphs/Sub_BT.asset").read_bytes())
    other.with_suffix(".asset.meta").write_text("guid: " + "d" * 32 + "\n")
    ws = Workspace(project)
    g = ws.graph("Bot_BT")
    spec = Speccer(ws, g).node(g.nodes[8])
    assert spec["_subTree"] == "Assets/Graphs/Sub_BT.asset"
    assert Builder(ws, g).node(spec) == strip(g.nodes[8])


def test_unresolved_and_duplicate_mappings_are_lossless(project):
    ws = Workspace(project)
    g = ws.graph("Bot_BT")
    for case in ("unknown-subgraph", "stale-variable", "duplicate", "stale-type", "unresolved-parent"):
        n = copy.deepcopy(g.nodes[8])
        mapping = n["_variablesMap"]
        if case == "unknown-subgraph":
            n["_subTree"]["_value"] = 80
        elif case == "stale-variable":
            mapping[0]["_targetSubGraphVariableID"] = "stale"
        elif case == "duplicate":
            mapping.append(copy.deepcopy(mapping[0]))
        elif case == "stale-type":
            mapping[0]["_type"] = "Other.Bot"
        else:
            mapping[0]["_targetVariableID"] = "missing"
        spec = Speccer(ws, g).node(n)
        assert "map" not in spec and spec["_variablesMap"] == {"raw": mapping}, case
        assert Builder(ws, g).node(spec) == strip(n), case


def test_raw_parameter_preserves_wrapper_and_literal_dollar(project):
    from nodecanvas_cli.container import ObjectRef

    ws = Workspace(project)
    g = ws.graph("Bot_BT")
    for value, inner in (
        ("$notAVariable", "string"),
        (g.ref_index(ObjectRef(3100)), "GameObject"),
    ):
        param = {"_value": value}
        spec = Speccer(ws, g).param(param, inner, None)
        assert spec == {"raw": param}
        assert Builder(ws, g).value(spec, f"BBParameter<{inner}>", None) == param
