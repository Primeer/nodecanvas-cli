"""Bad input ends in ``error:`` with a non-zero exit code, never in a traceback."""


def test_invalid_config(ncg, project):
    for text in ("[1]", '{"layout": 3}', "{"):
        (project / "nodecanvas-cli.json").write_text(text, encoding="utf-8")
        code, _, err = ncg("list")
        assert code == 2 and err.startswith("error:")


def test_missing_ops_file(ncg, project):
    code, _, err = ncg("apply", "Bot_BT", "nope.json")
    assert code == 1 and "nope.json" in err


def test_graph_name_matching_a_folder(ncg, project, monkeypatch):
    (project / "Assets/Bot_BT").mkdir()
    monkeypatch.chdir(project / "Assets")
    code, out, _ = ncg("show", "Bot_BT")
    assert code == 0 and "Bot_BT" in out


def test_retarget_needs_a_member(ncg):
    code, _, err = ncg("refactor", "retarget", "Bot", "--to", "Vector3", "--dry-run")
    assert code == 1 and "Type.Method" in err


def test_diff_rejects_options_as_revision(ncg, project):
    code, _, err = ncg("diff", "Bot_BT", f"--rev=--output={project / 'pwned'}")
    assert code == 1 and "not a revision" in err
    assert not (project / "pwned").exists()


def test_graph_with_infinity_can_be_edited(ncg, project):
    path = project / "Assets/Graphs/Sub_BT.asset"
    path.write_text(path.read_text().replace('waitTime":{"_value":0.5}', 'waitTime":{"_value":Infinity}'))
    code, out, err = ncg("show", "Sub_BT")
    assert code == 0, err
    (project / "ops.json").write_text('[{"op": "var-add", "name": "Extra", "type": "int"}]')
    code, _, err = ncg("apply", "Sub_BT", "ops.json")
    assert code == 0, err
    assert '"_value":Infinity' in path.read_text().replace("\n    ", " ")


def test_bad_ops_are_reported_without_writing(ncg, project):
    import json

    path = project / "Assets/Graphs/Bot_BT.asset"
    before = path.read_bytes()
    for bad in (
        None,
        True,
        1,
        "text",
        [None],
        [{"op": []}],
        {"op": "add", "node": {"$type": 123}, "parent": 0},
        {"op": "add", "parent": 0, "node": "Sequencer", "id": "#1"},
        {"op": "add", "parent": 0, "node": "Sequencer", "index": -1},
        {"op": "set", "node": 0, "path": "_position.x.y", "value": 12},
        {"op": "set", "node": 0, "path": "_position", "value": [1.0, float("inf")]},
        {"op": "set", "node": 0, "path": "_position", "value": [1, 2, 3]},
        {"op": "set", "from": 0, "to": 1, "path": "_targetNode.$ref", "value": "0", "raw": True},
        {"op": "unset", "node": 1, "path": "$type"},
        {"op": "disable", "from": 0, "to": 1, "value": "false"},
        {"op": "var-add", "name": "", "type": "int"},
        {"op": "var-add", "name": "Tiny", "type": "byte", "value": 257},
        {"op": "var-add", "name": "Fractional", "type": "int", "value": 2.5},
        {"op": "var-add", "name": "X", "type": "float", "value": "NaN"},
        {"op": "var-set", "name": "Speed", "public": "false"},
    ):
        (project / "ops.json").write_text(json.dumps(bad))
        code, _, err = ncg("apply", "Bot_BT", "ops.json", "--force")
        assert code == 1 and err.startswith("error:"), (bad, err)
        assert path.read_bytes() == before


def test_invalid_config_values(ncg, project):
    for text in (
        '{"layout":[]}',
        '{"scaffold":false}',
        '{"layout":{"grid":NaN}}',
        '{"layout":{"sizing":"fixed","__dict__":1}}',
        '{"scaffold":{"indent":true}}',
        '{"layout":{"grid":1e1000}}',
        '{"scaffold":{"indent":"text"}}',
    ):
        (project / "nodecanvas-cli.json").write_text(text)
        code, _, err = ncg("list")
        assert code == 2 and err.startswith("error:"), text


def test_scaffold_rejects_sibling_with_common_prefix(ncg, project):
    code, _, err = ncg("scaffold", "action", "TestAction", "--dir", "AssetsBackup")
    assert code == 1 and "inside Assets/" in err
    assert not (project / "AssetsBackup").exists()


def test_new_bad_numeric_literal(ncg, project):
    for spec in ("X:int=notanint", "Y:Vector3=[1,2,false]", "Z:float=Infinity", 'V:Vector3={"x":1,"x":2}'):
        code, _, err = ncg("new", "Assets/X.asset", "--kind", "bt", "--var", spec)
        assert code == 1 and err.startswith("error:")
        assert not (project / "Assets/X.asset").exists()


def test_malformed_generic_type_does_not_crash_lookup(project):
    from nodecanvas_cli.workspace import Workspace

    schema = Workspace(project).schema
    for key in ("Bot\x60", "Bot\x60broken", "Demo.Game.Bot\x60-1"):
        assert schema.find(key) is None
        assert schema.lookup(key) == []
        assert schema.display(key) == key
        assert schema.renamed(key) is None


def test_duplicate_keys_are_rejected_for_edits_and_configuration(ncg, project):
    graph = project / "Assets/Graphs/Bot_BT.asset"
    before = graph.read_bytes()
    (project / "ops.json").write_text('{"op":"set","node":1,"node":2,"path":"_comment","value":"wrong node"}')
    code, _, err = ncg("apply", "Bot_BT", "ops.json", "--force")
    assert code == 1 and "duplicate JSON key" in err
    assert graph.read_bytes() == before
    (project / "nodecanvas-cli.json").write_text('{"layout":{"grid":20,"grid":40}}')
    code, _, err = ncg("list")
    assert code == 2 and "duplicate JSON key" in err
