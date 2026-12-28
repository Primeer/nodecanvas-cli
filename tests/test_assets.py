import json
import re


def strip_ids(text):
    return [re.sub(r"#\d+", "#", line) for line in text.splitlines()[1:]]


def test_new_graph(ncg, project):
    code, out, err = ncg(
        "new", "Assets/Graphs/Fresh_BT.asset", "--kind", "bt", "--var", "Self:Bot:pub", "--var", "Range:float=4"
    )
    assert code == 0, err
    meta = (project / "Assets/Graphs/Fresh_BT.asset.meta").read_text()
    assert re.search(r"^guid: [0-9a-f]{32}$", meta, re.M) and "mainObjectFileID: 11400000" in meta
    code, out, _ = ncg("vars", "Fresh_BT")
    assert "$Range: float = 4.0" in out and "$Self: Bot  pub" in out
    assert ncg("lint", "Fresh_BT")[0] == 0
    assert ncg("new", "Assets/Graphs/Fresh_BT.asset", "--kind", "bt")[0] == 1  # already exists


def test_new_fsm_and_dialogue(ncg, project):
    assert ncg("new", "Assets/Graphs/Fresh_FSM.asset", "--kind", "fsm")[0] == 0
    assert ncg("new", "Assets/Graphs/Fresh_DT.asset", "--kind", "dt")[0] == 0
    assert "[FSM]" in ncg("show", "Fresh_FSM")[1] and "[DT]" in ncg("show", "Fresh_DT")[1]


def test_new_uses_installed_serializer_version_instead_of_an_old_graph(ncg, project):
    source = project / "Assets/Stubs/GraphSource.cs"
    source.write_text(
        "namespace NodeCanvas.Framework.Internal { public class GraphSource { "
        "public const float FRAMEWORK_VERSION = 3.42f; } }"
    )
    assert ncg("new", "Assets/Graphs/New.asset", "--kind", "bt")[0] == 0
    assert "_version: 3.42" in (project / "Assets/Graphs/New.asset").read_text()
    source.write_text(source.read_text().replace("3.42f", "4.0f"))
    code, _, err = ncg("new", "Assets/Graphs/Other.asset", "--kind", "fsm")
    assert code and "4.0 is not supported" in err
    assert not (project / "Assets/Graphs/Other.asset").exists()


def test_extract_then_inline_restores_the_tree(ncg, project):
    original = strip_ids(ncg("show", "Bot_BT")[1])
    code, out, err = ncg("extract", "Bot_BT", "4", "Assets/Graphs/Strike_BT.asset", "--name", "Strike")
    assert code == 0, err
    tree = ncg("show", "Bot_BT")[1]
    assert 'SubTree "Strike" → Strike_BT {Self←$Self, Target←$Target, Cool time←$Cool time}' in tree
    sub = ncg("show", "Strike_BT")[1]
    assert "Self:Bot(pub)  Target:Unit(pub)  Cool time:float(pub)" in sub and "#1 @Self.Attack($Target)" in sub
    assert ncg("lint", "Bot_BT", "Strike_BT")[0] == 0
    code, out, err = ncg("inline", "Bot_BT", "4")
    assert code == 0, err
    assert strip_ids(ncg("show", "Bot_BT")[1]) == original


def test_extract_maps_written_variables_back(ncg, project):
    code, out, err = ncg("extract", "Sub_BT", "0", "Assets/Graphs/Inner_BT.asset")
    assert code == 0, err
    assert "SubTree → Inner_BT {Alert→$Alert}" in ncg("show", "Sub_BT")[1]


def test_inline_rejects_constant_mappings(ncg, project):
    ops = [
        {
            "op": "set",
            "node": "8",
            "path": "_variablesMap.1",
            "raw": True,
            "value": {
                "_targetSubGraphVariableID": json.loads(ncg("node", "Bot_BT", "8", "--raw")[1])["8"]["node"][
                    "_variablesMap"
                ][1]["_targetSubGraphVariableID"],
                "_canWrite": True,
                "_type": "System.Boolean",
                "_value": {"$content": True, "$type": "System.Boolean"},
            },
        }
    ]
    (project / "ops.json").write_text(json.dumps(ops))
    assert ncg("apply", "Bot_BT", project / "ops.json")[0] == 0
    code, _, err = ncg("inline", "Bot_BT", "8")
    assert code == 1 and "mapped to constants: Alert" in err


def test_copy_between_graphs(ncg, project):
    assert ncg("new", "Assets/Graphs/Fresh_BT.asset", "--kind", "bt")[0] == 0
    (project / "ops.json").write_text(json.dumps([{"op": "add", "node": "Sequencer"}]))
    assert ncg("apply", "Fresh_BT", project / "ops.json")[0] == 0
    code, _, err = ncg("copy", "Bot_BT", "4", "Fresh_BT", "0")
    assert code == 1 and "$Cool time" in err and "--create-vars" in err
    code, out, err = ncg("copy", "Bot_BT", "4", "Fresh_BT", "0", "--create-vars")
    assert code == 0, err
    tree = ncg("show", "Fresh_BT")[1]
    assert "Cooldown [coolDownTime=$Cool time]" in tree and "@Self.Attack($Target)" in tree
    assert ncg("lint", "Fresh_BT")[0] == 0


def test_variable_visibility_by_pattern(ncg, project):
    args = ["new", "Assets/Graphs/Mixed_BT.asset", "--kind", "bt", "--from", "Bot_BT:4"]
    code, out, err = ncg(*args, "--private-vars", "Cool *", "--private-vars=Nope*")
    assert code == 0, err
    assert "warning: --private-vars 'Nope*' matches no created variable" in err
    head = ncg("show", "Mixed_BT")[1].splitlines()[1] + "  "
    assert "Cool time:float  " in head and "Target:Unit(pub)" in head and "Self:Bot(pub)" in head
    assert ncg("new", "Assets/Graphs/Fresh_BT.asset", "--kind", "bt")[0] == 0
    code, out, err = ncg("copy", "Bot_BT", "4", "Fresh_BT", "root", "--create-vars", "--public-vars", "T*")
    assert code == 0, err
    head = ncg("show", "Fresh_BT")[1].splitlines()[1] + "  "
    assert "Target:Unit(pub)" in head and "Cool time:float  " in head and "Self:Bot  " in head


def test_copy_within_graph_keeps_variables(ncg, project):
    code, out, err = ncg("copy", "Bot_BT", "4", ".", "0", "--index", "0")
    assert code == 0, err
    tree = ncg("show", "Bot_BT")[1]
    assert tree.count("Cooldown [coolDownTime=$Cool time]") == 2
    assert ncg("lint", "Bot_BT")[0] == 0


def test_works_without_nodecanvas_sources(ncg, project):
    import shutil

    shutil.rmtree(project / "Assets/Stubs")
    _, out, _ = ncg("show", "Bot_BT")
    assert "#3 ? !$Alert" in out and "Cooldown [coolDownTime=$Cool time]" in out and "$Speed *= 2.0" in out
    (project / "ops.json").write_text(
        json.dumps(
            [{"op": "add", "parent": "2", "node": {"$type": "ActionNode", "_action": {"$type": "Wait", "waitTime": 2}}}]
        )
    )
    assert ncg("apply", "Bot_BT", project / "ops.json")[0] == 0
    code, out, err = ncg("extract", "Bot_BT", "4", "Assets/Graphs/Strike_BT.asset")
    assert code == 0, err
    assert "SubTree → Strike_BT" in ncg("show", "Bot_BT")[1]
    (project / "ops.json").write_text(json.dumps([{"op": "add", "parent": "2", "node": {"$type": "NoSuchNode"}}]))
    code, out, err = ncg("apply", "Bot_BT", project / "ops.json")
    assert code == 1 and err.startswith("error:") and "Traceback" not in err
    _, out, _ = ncg("lint", "Bot_BT")
    assert "no-nodecanvas-src" in out


def test_copy_as_root_and_new_from(ncg, project):
    assert ncg("new", "Assets/Graphs/Empty_BT.asset", "--kind", "bt")[0] == 0
    code, out, err = ncg("copy", "Bot_BT", "4", "Empty_BT", "root", "--create-vars")
    assert code == 0, err
    tree = ncg("show", "Empty_BT", "--positions")[1]
    assert "#0 Cooldown [coolDownTime=$Cool time] @(0,0)" in tree and "└─#1 @Self.Attack($Target)" in tree
    code, _, err = ncg("copy", "Bot_BT", "4", "Empty_BT", "root", "--create-vars")
    assert code == 1 and "already has a root" in err
    code, out, err = ncg("new", "Assets/Graphs/Strike_BT.asset", "--kind", "bt", "--from", "Bot_BT:4")
    assert code == 0, err
    assert "#0 Cooldown" in ncg("show", "Strike_BT")[1]
    assert "Cool time:float(pub)" in ncg("show", "Strike_BT")[1]
    assert "Cool time:float(pub)" not in ncg("show", "Empty_BT")[1]
    assert ncg("new", "Assets/Graphs/Priv_BT.asset", "--kind", "bt", "--from", "Bot_BT:4", "--private-vars")[0] == 0
    assert "Cool time:float  " in ncg("show", "Priv_BT")[1] + "  "
    assert ncg("lint", "Strike_BT", "Empty_BT")[0] == 0


def test_copies_remap_object_references(ncg, project):
    from nodecanvas_cli.container import ObjectRef
    from nodecanvas_cli.workspace import Workspace

    audio = ObjectRef(8300000, "a" * 32, 3)
    ws = Workspace(project)
    g = ws.graph("Talk_DT")
    g.nodes[0]["statement"]["_audio"] = g.ref_index(audio)
    ws.save(g)
    code, _, err = ncg("new", "Assets/Graphs/Copy_DT.asset", "--kind", "dt", "--from", "Talk_DT:0")
    assert code == 0, err
    c = Workspace(project).graph("Copy_DT")
    assert c.ref(c.nodes[0]["statement"]["_audio"]) == audio, c.refs
    # a destination with references of its own: the clip is appended, not aliased to its index 1
    from nodecanvas_cli.assets import clone

    ws = Workspace(project)
    src, dst = ws.graph("Talk_DT"), ws.graph("Bot_BT")
    copies, _ = clone(ws, src, dst, [src.nodes[0]], {})
    assert dst.ref(copies[0]["statement"]["_audio"]) == audio and len(dst.refs) == 3


def test_object_ref_slots_follow_field_types(project):
    from nodecanvas_cli.assets import object_ref_slots
    from nodecanvas_cli.workspace import Workspace

    ws = Workspace(project)
    g = ws.graph("Talk_DT")
    node = {
        "$type": "NodeCanvas.DialogueTrees.StatementNode",
        "statement": {"_text": "hi", "_audio": 3},
        "_position": {"x": 1, "y": 2},
    }
    task = {
        "$type": "NodeCanvas.Framework.Internal.ReflectedActionWrapper",
        "parameters": [{"_type": "UnityEngine.GameObject", "_value": 4}, {"_type": "System.Int32", "_value": 5}],
    }
    slots = object_ref_slots(ws, g, node) + object_ref_slots(ws, g, task)
    assert sorted(h[k] for h, k in slots) == [3, 4]


def test_copy_dialogue_rebinds_jump_to_the_copied_statement(ncg, project):
    from nodecanvas_cli.workspace import Workspace

    code, _, err = ncg("new", "Assets/Copy_DT.asset", "--kind", "dt", "--from", "Talk_DT:0")
    assert code == 0, err
    ws = Workspace(project)
    src = ws.graph("Talk_DT")
    dst = ws.graph("Copy_DT")
    jump = dst.nodes[5]["_sourceNodeUID"]["_targetNodeUID"]
    assert jump == dst.nodes[2].get("_UID") and jump != src.nodes[2]["_UID"]
    assert "Jump → #2" in ncg("show", "Copy_DT")[1]
    assert "jump-missing" not in ncg("dt", "lint", "Copy_DT")[1]


def test_copy_fsm_includes_variables_used_only_by_transitions(ncg, project):
    from nodecanvas_cli.workspace import Workspace

    code, _, err = ncg("new", "Assets/Copy_FSM.asset", "--kind", "fsm", "--from", "Bot_FSM:0")
    assert code == 0, err
    g = Workspace(project).graph("Copy_FSM")
    assert "Alert" in g.variables and g.variables["Alert"].get("_isPublic")
    assert g.connections[0]["_condition"]["valueA"]["_targetVariableID"] == g.variables["Alert"]["_id"]


def test_copy_rejects_other_graph_kind_and_orphan_jump(ncg, project):
    for source, kind in (("Talk_DT:0", "fsm"), ("Talk_DT:5", "dt")):
        code, _, err = ncg("new", "Assets/Bad.asset", "--kind", kind, "--from", source, "--force")
        assert code == 1 and err.startswith("error:")
        assert not (project / "Assets/Bad.asset").exists()


def test_inline_keeps_disabled_edge_and_child_weight(ncg, project):
    from nodecanvas_cli.workspace import Workspace

    ws = Workspace(project)
    g = ws.graph("Bot_BT")
    g.connection(g.nodes[6], g.nodes[8])["_isDisabled"] = True
    ws.save(g)
    code, _, err = ncg("inline", "Bot_BT", "8")
    assert code == 0, err
    assert "[off] (w=3.0) #8" in ncg("show", "Bot_BT")[1]


def test_extract_keeps_bidirectional_nested_mapping(ncg, project):
    from nodecanvas_cli.workspace import Workspace

    ws = Workspace(project)
    g = ws.graph("Bot_BT")
    g.nodes[8]["_variablesMap"][1]["_canWrite"] = True
    ws.save(g)
    code, _, err = ncg("extract", "Bot_BT", "8", "Assets/Inner_BT.asset")
    assert code == 0, err
    assert "Alert↔$Alert" in ncg("show", "Bot_BT")[1]


def test_copy_dialogue_preserves_actor_parameters(ncg, project):
    from nodecanvas_cli.workspace import Workspace

    code, _, err = ncg("new", "Assets/Copy_DT.asset", "--kind", "dt", "--from", "Talk_DT:0")
    assert code == 0, err
    ws = Workspace(project)
    assert (
        ws.graph("Copy_DT").data["derivedData"]["actorParameters"]
        == ws.graph("Talk_DT").data["derivedData"]["actorParameters"]
    )
    assert "unknown-actor" not in ncg("dt", "lint", "Copy_DT")[1]
