import json

import pytest


def _apply(ncg, project, graph, ops, *flags):
    (project / "ops.json").write_text(json.dumps(ops))
    return ncg("apply", graph, project / "ops.json", *flags)


def _guid(project, name):
    meta = (project / f"Assets/Graphs/{name}.asset.meta").read_text()
    return next(line.split()[1] for line in meta.splitlines() if line.startswith("guid:"))


def _text(project, name="Bot_BT"):
    return (project / f"Assets/Graphs/{name}.asset").read_text()


def _graph(project, name="Bot_BT"):
    from nodecanvas_cli.workspace import Workspace

    return Workspace(project).graph(name)


def test_stale_mapping_fix_rechecks_the_target_and_keeps_other_entries(ncg, project):
    mappings = _graph(project).node("8")["_variablesMap"]
    live = mappings[0]["_targetSubGraphVariableID"]
    stale = "deadbeef-0000-0000-0000-0123456789ab"
    path = project / "Assets/Graphs/Bot_BT.asset"
    path.write_text(path.read_text().replace(live, stale))
    issues = json.loads(ncg("lint", "Bot_BT", "--json")[1])
    fix = next(i["fix"] for i in issues if i["code"] == "stale-mapping")
    assert fix == {"op": "prune-mapping", "node": "8", "variableId": stale}
    before = path.read_bytes()
    assert _apply(ncg, project, "Bot_BT", [fix], "--dry-run")[0] == 0
    assert path.read_bytes() == before
    path.write_text(path.read_text().replace(stale, live))
    code, _, err = _apply(ncg, project, "Bot_BT", [fix | {"variableId": live}])
    assert code and "still declares" in err
    assert _apply(ncg, project, "Bot_BT", [fix])[0] != 0
    path.write_bytes(before)
    assert _apply(ncg, project, "Bot_BT", [fix])[0] == 0
    assert _graph(project).node("8")["_variablesMap"] == mappings[1:]


def test_missing_variable_id_in_child_cannot_trigger_a_mapping_deletion(ncg, project):
    live = _graph(project).node("8")["_variablesMap"][0]["_targetSubGraphVariableID"]
    child = project / "Assets/Graphs/Sub_BT.asset"
    child.write_text(child.read_text().replace(live, ""))
    before = _text(project)
    issues = json.loads(ncg("lint", "Bot_BT", "--json")[1])
    assert any(i["code"] == "invalid-variable" for i in issues)
    assert not any(i["code"] == "stale-mapping" for i in issues)
    code, _, err = _apply(ncg, project, "Bot_BT", [{"op": "prune-mapping", "node": "8", "variableId": live}])
    assert code != 0 and "cannot check mappings" in err
    assert _text(project) == before


def test_subgraph_set_leaves_no_trace_of_the_old_graph(ncg, project):
    old = _guid(project, "Sub_BT")
    assert old in _text(project)
    code, out, _ = _apply(
        ncg, project, "Bot_BT", [{"op": "subgraph-set", "node": "8", "graph": "Patrol_BT"}], "--dry-run"
    )
    assert code == 0 and "removed the unused object reference to Sub_BT" in out
    assert old in _text(project)  # dry run
    assert _apply(ncg, project, "Bot_BT", [{"op": "subgraph-set", "node": "8", "graph": "Patrol_BT"}])[0] == 0
    assert old not in _text(project) and _guid(project, "Patrol_BT") in _text(project)
    g = _graph(project)
    assert g.ref(g.node("8")["_subTree"]["_value"]).guid == _guid(project, "Patrol_BT")
    assert "Patrol_BT" in ncg("show", "Bot_BT")[1]


def test_all_references_gone_makes_an_empty_list(ncg, project):
    assert _apply(ncg, project, "Bot_BT", [{"op": "subgraph-set", "node": "8", "graph": None}])[0] == 0
    assert "_objectReferences: []" in _text(project)


def test_an_index_in_a_field_of_unknown_type_keeps_its_entry(ncg, project):
    assert _apply(ncg, project, "Bot_BT", [{"op": "subgraph-set", "node": "8", "graph": "Patrol_BT"}])[0] == 0
    g = _graph(project)
    keep = len(g.refs)
    ops = [
        {"op": "subgraph-set", "node": "8", "graph": "Sub_BT"},
        {"op": "set", "node": "8", "path": "_mystery", "raw": True, "value": keep - 1},
    ]
    assert _apply(ncg, project, "Bot_BT", ops)[0] == 0
    assert _guid(project, "Patrol_BT") in _text(project)  # _mystery may be holding that index


def test_nulling_keeps_indices_when_a_use_is_uncertain(ncg, project):
    from nodecanvas_cli.container import ObjectRef
    from nodecanvas_cli.typedwalk import prune_refs
    from nodecanvas_cli.workspace import Workspace

    ws = Workspace(project)
    g = ws.graph("Bot_BT")
    node = g.node("8")
    used = node["_subTree"]["_value"]
    g.refs[:] = [ObjectRef(0), ObjectRef(11400000, "a" * 32, 2), g.refs[used], ObjectRef(11400000, "b" * 32, 2)]
    node["_subTree"]["_value"] = 2
    node["_mystery"] = 7  # an int nothing can explain: indices must not move
    removed = prune_refs(ws, g)
    assert [r.guid for r in removed] == ["a" * 32, "b" * 32]
    assert g.refs[1].is_null and len(g.refs) == 3 and node["_subTree"]["_value"] == 2


def test_compacting_renumbers_when_every_use_is_known(ncg, project):
    from nodecanvas_cli.container import ObjectRef
    from nodecanvas_cli.typedwalk import prune_refs
    from nodecanvas_cli.workspace import Workspace

    ws = Workspace(project)
    g = ws.graph("Bot_BT")
    node = g.node("8")
    sub = g.refs[node["_subTree"]["_value"]]
    g.refs[:] = [ObjectRef(0), ObjectRef(11400000, "a" * 32, 2), sub]
    node["_subTree"]["_value"] = 2
    assert [r.guid for r in prune_refs(ws, g)] == ["a" * 32]
    assert [r.guid for r in g.refs] == [None, sub.guid] and node["_subTree"]["_value"] == 1


def test_object_value_of_a_variable_is_a_use(ncg, project):
    from nodecanvas_cli.typedwalk import stale_refs
    from nodecanvas_cli.workspace import Workspace

    ops = [{"op": "var-add", "name": "Tree", "type": "NodeCanvas.BehaviourTrees.BehaviourTree", "value": "Patrol_BT"}]
    assert _apply(ncg, project, "Sub_BT", ops)[0] == 0
    assert _guid(project, "Patrol_BT") in _text(project, "Sub_BT")
    ws = Workspace(project)
    assert stale_refs(ws, ws.graph("Sub_BT")) == []


def test_recovery_state_keeps_its_indices(ncg, project):
    from nodecanvas_cli.container import ObjectRef
    from nodecanvas_cli.typedwalk import stale_refs
    from nodecanvas_cli.workspace import Workspace

    ws = Workspace(project)
    g = ws.graph("Sub_BT")
    g.refs[:] = [ObjectRef(0), ObjectRef(11400000, "a" * 32, 2)]
    g.nodes[0]["_wrapped"] = {"_recoveryState": json.dumps({"target": {"_value": 1}})}
    assert stale_refs(ws, g) == []
    g.nodes[0]["_wrapped"]["_recoveryState"] = "{broken"
    assert stale_refs(ws, g) == []


def test_lint_reports_entries_already_in_a_file(ncg, project):
    path = project / "Assets/Graphs/Bot_BT.asset"
    lines = path.read_text().split("\n")
    i = next(k for k, line in enumerate(lines) if line.startswith("  _objectReferences:"))
    end = i + 1
    while lines[end].startswith("  - "):
        end += 1
    lines.insert(end, "  - {fileID: 11400000, guid: " + _guid(project, "Patrol_BT") + ", type: 2}")
    path.write_text("\n".join(lines))
    issues = json.loads(ncg("lint", "Bot_BT", "--json")[1])
    issue = next(i for i in issues if i["code"] == "stale-object-ref")
    assert "Patrol_BT" in issue["message"] and issue["severity"] == "warning"
    assert _apply(ncg, project, "Bot_BT", [{"op": "var-add", "name": "N", "type": "int"}])[0] == 0
    assert not [i for i in json.loads(ncg("lint", "Bot_BT", "--json")[1]) if i["code"] == "stale-object-ref"]


def test_subgraph_set_carries_the_mapping_by_name(ncg, project):
    sub = [{"op": "var-add", "name": "Shared", "type": "float", "public": True}]
    assert _apply(ncg, project, "Sub_BT", sub)[0] == 0
    assert _apply(ncg, project, "Patrol_BT", sub)[0] == 0
    extra = [{"op": "var-add", "name": "OnlyHere", "type": "float", "public": True}]
    assert _apply(ncg, project, "Sub_BT", extra)[0] == 0
    ops = [
        {"op": "var-add", "name": "Mine", "type": "float"},
        {"op": "map", "node": "8", "map": {"Shared": "<-$Mine", "OnlyHere": "<-$Mine"}},
    ]
    assert _apply(ncg, project, "Bot_BT", ops)[0] == 0
    code, out, _ = _apply(ncg, project, "Bot_BT", [{"op": "subgraph-set", "node": "8", "graph": "Patrol_BT"}])
    assert code == 0 and "$OnlyHere" in out and "removed" in out
    entries = _graph(project).node("8")["_variablesMap"]
    new_id = _graph(project, "Patrol_BT").var_by_name("Shared")["_id"]
    assert [m["_targetSubGraphVariableID"] for m in entries] == [new_id]
    assert not [i for i in json.loads(ncg("lint", "Bot_BT", "--json")[1]) if i["code"] == "stale-mapping"]


@pytest.mark.parametrize("command", ["copy", "new", "extract"])
def test_copied_object_variables_keep_their_object(ncg, project, command):
    ops = [
        {"op": "var-add", "name": "Tree", "type": "NodeCanvas.BehaviourTrees.BehaviourTree", "value": "Patrol_BT"},
        {
            "op": "add",
            "parent": "0",
            "id": "n",
            "node": {
                "$type": "ActionNode",
                "_action": {"$type": "SetVariable<NodeCanvas.BehaviourTrees.BehaviourTree>", "valueA": "$Tree"},
            },
        },
    ]
    assert _apply(ncg, project, "Sub_BT", ops)[0] == 0
    tree = ncg("show", "Sub_BT")[1]
    nid = next(line for line in tree.splitlines() if "$Tree" in line).split("#")[1].split()[0]
    if command == "copy":
        assert ncg("copy", "Sub_BT", nid, "Patrol_BT", "0", "--create-vars")[0] == 0
        name = "Patrol_BT"
    elif command == "new":
        assert ncg("new", "Assets/Graphs/Fresh.asset", "--kind", "bt", "--from", f"Sub_BT:{nid}")[0] == 0
        name = "Fresh"
    else:
        assert ncg("extract", "Sub_BT", nid, "Assets/Graphs/Fresh.asset")[0] == 0
        name = "Fresh"
    g = _graph(project, name)
    assert g.ref(g.var_by_name("Tree")["_value"]).guid == _guid(project, "Patrol_BT")


@pytest.mark.parametrize(
    "op",
    [
        {"op": "subgraph-set", "node": 8, "graph": "Bot_FSM"},
        {"op": "subgraph-set", "node": 8, "graph": 17},
        {"op": "subgraph-set", "node": 8, "graph": True},
        {"op": "subgraph-set", "node": 8, "graph": False},
        {"op": "subgraph-set", "node": 8},
        {"op": "subgraph-set", "node": 8, "graph": "Sub_BT", "field": "_name"},
        {"op": "subgraph-set", "node": 0, "graph": "Sub_BT", "field": "_name"},
        {"op": "map", "node": 8, "map": []},
        {"op": "add", "parent": "0", "node": {"$type": "SubTree", "_subTree": "Bot_FSM"}},
        {"op": "add", "parent": "0", "node": {"$type": "NodeCanvas.DialogueTrees.StatementNode"}},
        {"op": "set", "node": 5, "path": "_action", "value": {"$type": "NodeCanvas.Tasks.Conditions.CheckBoolean"}},
        {"op": "set", "node": 5, "path": "_action", "value": {"check": "Bot.IsDead"}},
    ],
)
def test_invalid_assignment_refused_even_when_forced(ncg, project, op):
    before = _text(project)
    code, _, err = _apply(ncg, project, "Bot_BT", [op], "--force")
    assert code == 1 and "error:" in err
    assert _text(project) == before


def test_reference_uses_actual_main_file_id(ncg, project):
    path = project / "Assets/Graphs/Patrol_BT.asset"
    path.write_text(path.read_text().replace("&11400000", "&11400123"))
    code, _, err = _apply(ncg, project, "Bot_BT", [{"op": "subgraph-set", "node": 8, "graph": "Patrol_BT"}])
    assert code == 0, err
    g = _graph(project)
    assert g.subgraph_ref(g.nodes[8]).file_id == 11400123


def test_preserve_used_null_slot_while_pruning(project):
    from nodecanvas_cli.container import ObjectRef
    from nodecanvas_cli.typedwalk import prune_refs
    from nodecanvas_cli.workspace import Workspace

    ws = Workspace(project)
    g = ws.graph("Sub_BT")
    g.refs.clear()
    assert g.ref_index(ObjectRef(0)) == 0 and len(g.refs) == 1
    g.refs.extend([ObjectRef(11400000, "a" * 32, 2), ObjectRef(0)])
    g.nodes[0]["_mystery"] = 2
    assert [ref.guid for ref in prune_refs(ws, g)] == ["a" * 32]
    assert len(g.refs) == 3 and g.refs[2].is_null
    assert g.ref_index(ObjectRef(11400000, "b" * 32, 2)) == 3


def test_duplicate_guid_cannot_redirect_a_graph_reference(ncg, project):
    from nodecanvas_cli.project import Project

    meta = project / "Assets/Graphs/Patrol_BT.asset.meta"
    meta.write_text((project / "Assets/Graphs/Sub_BT.asset.meta").read_text())
    guid = _guid(project, "Sub_BT")
    assert guid not in Project(project).guid_to_path
    issues = json.loads(ncg("lint", "--json")[1])
    assert any(i["code"] == "duplicate-guid" and guid in i["message"] for i in issues)
    before = _text(project)
    code, _, err = _apply(ncg, project, "Bot_BT", [{"op": "subgraph-set", "node": 8, "graph": "Patrol_BT"}])
    assert code == 1 and "unique" in err
    assert _text(project) == before


def test_missing_main_file_id_is_not_a_valid_subgraph(ncg, project):
    path = project / "Assets/Graphs/Sub_BT.asset"
    path.write_text(path.read_text().replace("&11400000", "&11400123"))
    code, out, _ = ncg("lint", "Bot_BT", "--json")
    assert code == 1 and any(i["code"] == "missing-subgraph" for i in json.loads(out))


def test_unknown_field_cannot_silently_retarget_an_object(ncg, project):
    from nodecanvas_cli.workspace import Workspace

    ws = Workspace(project)
    g = ws.graph("Bot_BT")
    g.nodes[4]["_custom"] = {"$type": "Example.Unknown", "data": 1}
    ws.save(g)
    before = _text(project)
    code, _, err = ncg("extract", "Bot_BT", "4", "Assets/Unsafe.asset", "--force")
    assert code == 1 and "possible object reference 1" in err
    assert before == _text(project) and not (project / "Assets/Unsafe.asset").exists()


def test_reference_compaction_keeps_decimal_strings_and_clears_stale_zero(project):
    from nodecanvas_cli.container import ObjectRef
    from nodecanvas_cli.typedwalk import prune_refs
    from nodecanvas_cli.workspace import Workspace

    ws = Workspace(project)
    g = ws.graph("Bot_BT")
    node = g.node(8)
    sub = g.subgraph_ref(node)
    other = ObjectRef(11400000, "a" * 32, 2)
    g.refs[:] = [other, ObjectRef(42), sub]
    node["_subTree"]["_value"] = "2"
    assert [ref.file_id for ref in prune_refs(ws, g)] == [11400000, 42]
    assert g.refs == [ObjectRef(0), sub]
    assert node["_subTree"]["_value"] == "1"
    ws.save(g)
    restored = Workspace(project).graph("Bot_BT")
    assert restored.subgraph_ref(restored.node(8)) == sub


def test_explicit_zero_reference_survives_reassigning_same_asset(ncg, project):
    from nodecanvas_cli.workspace import Workspace

    ws = Workspace(project)
    g = ws.graph("Bot_BT")
    sub = g.subgraph_ref(g.node(8))
    g.refs[:] = [sub]
    g.node(8)["_subTree"]["_value"] = 0
    ws.save(g)
    code, _, err = _apply(ncg, project, "Bot_BT", [{"op": "subgraph-set", "node": 8, "graph": "Sub_BT"}])
    assert code == 0, err
    restored = Workspace(project).graph("Bot_BT")
    assert restored.subgraph_ref(restored.node(8)) == sub
