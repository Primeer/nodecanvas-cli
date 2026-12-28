"""Regression tests for partial scans, corrupt input and safe editing."""

import json
from pathlib import Path

import pytest

from nodecanvas_cli.container import UnityFile
from nodecanvas_cli.workspace import Workspace


def damaged(project, value, name="Invalid"):
    path = project / f"Assets/Graphs/{name}.asset"
    path.write_text(f"--- !u!114 &11400000\nMonoBehaviour:\n  _serializedGraph: {value}\n  _objectReferences: []\n")
    return path


@pytest.mark.parametrize(
    "value",
    [
        "'{bad}'",
        "'[]'",
        "'null'",
        """'{"nodes":[null]}'""",
        """'{"nodes":[],"connections":null}'""",
        """'{"nodes":[],"connections":[{}]}'""",
        """'{"nodes":[],"localBlackboard":{"_variables":{"v":false}}}'""",
        "'unterminated",
    ],
)
def test_scan_reports_corrupt_graph_once(ncg, project, value):
    damaged(project, value)
    code, out, err = ncg("list", "--json")
    assert code == 0 and len(json.loads(out)) == 7
    assert err.count("Invalid.asset") == 1
    code, out, err = ncg("lint", "--json")
    issues = [i for i in json.loads(out) if i["code"] == "unreadable-graph"]
    assert code == 1 and len(issues) == 1 and issues[0]["graph"] == "Assets/Graphs/Invalid.asset"
    assert "Invalid.asset" in ncg("refs", "Bot.Attack")[2]


def test_bad_subgraph_does_not_hide_parents(ncg, project):
    damaged(project, "'{broken}'", name="Sub_BT")
    code, out, err = ncg("lint", "--json")
    assert code == 1 and any(i["code"] == "unreadable-graph" for i in json.loads(out))
    code, out, err = ncg("show", "Bot_BT", "--expand")
    assert code == 0 and "Sub_BT" in out and "Sub_BT.asset" in err


def test_incomplete_global_refactor_refuses_partial_save(ncg, project):
    damaged(project, "'{bad}'")
    graph = project / "Assets/Graphs/Bot_BT.asset"
    before = graph.read_bytes()
    code, out, err = ncg("refactor", "rename-member", "Bot.Attack", "Charge")
    assert code == 1 and "Invalid.asset" in err
    assert graph.read_bytes() == before


def test_double_quoted_graph_discovered(ncg, project):
    damaged(project, json.dumps('{"nodes":[],"connections":[]}'), name="Double")
    assert "Double.asset" in ncg("list")[1]


def test_expanded_positions_and_depth(ncg):
    tree = ncg("show", "Bot_BT", "--expand", "--positions")[1]
    assert "┆ ├─#2 wait 0.5s @(200,140)" in tree
    tree = ncg("show", "Bot_BT", "--depth", "1")[1]
    assert "children" in tree and "#5 " not in tree and "unreachable" not in tree
    assert "(w=3.0) #8" in ncg("show", "Bot_BT", "--node", "8")[1]


def test_no_graph_fallback_for_empty_or_outside_query(ncg, project, tmp_path):
    outside = tmp_path / "Other.asset"
    outside.write_bytes((project / "Assets/Graphs/Sub_BT.asset").read_bytes())
    for name in (" ", outside, Path("../Other.asset")):
        assert ncg("show", name)[0] == 1


def test_corrupt_scalar_cannot_consume_next_document(project):
    text = (
        "--- !u!114 &1\n  _serializedGraph: 'broken\n  _objectReferences: []\n"
        "--- !u!114 &2\n  _boundGraphSerialization: '{\"nodes\":[]}'\n  _boundGraphObjectReferences: []\n"
    )
    f = UnityFile(project / "Prefab.prefab", "Prefab.prefab", text.encode())
    first, second = f.slots()
    from nodecanvas_cli.container import ContainerError

    with pytest.raises(ContainerError, match="unterminated"):
        f.load(first)
    assert f.load(second).data["nodes"] == []


def test_save_rejects_external_edit(project):
    ws = Workspace(project)
    graph = ws.graph("Bot_BT")
    path = project / graph.loaded.slot.path
    external = path.read_bytes() + b"# changed in Editor\n"
    path.write_bytes(external)
    from nodecanvas_cli.container import ContainerError

    with pytest.raises(ContainerError, match="changed"):
        ws.save(graph)
    assert path.read_bytes() == external


def test_new_protects_existing_meta(ncg, project):
    meta = project / "Assets/Graphs/New.asset.meta"
    meta.write_text("guid: existing\n")
    code, _, err = ncg("new", "Assets/Graphs/New.asset", "--kind", "bt")
    assert code == 1 and ".meta" in err
    assert meta.read_text() == "guid: existing\n" and not meta.with_suffix("").exists()


def test_extract_rolls_back_failure_after_creation(ncg, project, monkeypatch):
    from nodecanvas_cli.storage import Change

    original = project / "Assets/Graphs/Bot_BT.asset"
    before = original.read_bytes()
    install = Change.install
    saved = []

    def fail_last(self, staged):
        if self.path == original:
            raise OSError("editor locked the original")
        install(self, staged)
        saved.append(self.path)

    monkeypatch.setattr(Change, "install", fail_last)
    code, out, err = ncg("extract", "Bot_BT", "4", "Assets/Graphs/Part.asset")
    assert code == 1 and "locked" in err and "saved " not in out
    assert len(saved) == 2 and not any(p.exists() for p in saved)
    assert original.read_bytes() == before
    assert not list(project.rglob(".nodecanvas-*"))


def test_failed_save_many_preserves_every_file_and_can_retry(project, monkeypatch):
    from nodecanvas_cli.storage import Change

    ws = Workspace(project)
    graphs = [ws.graph("Bot_BT"), ws.graph("Sub_BT")]
    paths = [project / g.loaded.slot.path for g in graphs]
    originals = [p.read_bytes() for p in paths]
    for g in graphs:
        g.nodes[0]["_name"] = "Renamed"
    install = Change.install

    def fail_second(self, staged):
        if self.path == paths[1]:
            raise OSError("disk failure")
        install(self, staged)

    with monkeypatch.context() as patch:
        patch.setattr(Change, "install", fail_second)
        with pytest.raises(OSError, match="disk failure"):
            ws.save_many(graphs)
    assert [p.read_bytes() for p in paths] == originals
    ws.save_many(graphs)
    assert all(b"Renamed" in p.read_bytes() for p in paths)


def test_new_does_not_overwrite_meta_appearing_during_write(ncg, project, monkeypatch):
    from nodecanvas_cli.storage import Change

    install = Change.install

    def concurrent_creation(self, staged):
        if self.path.suffix == ".meta":
            self.path.write_bytes(b"concurrent")
        install(self, staged)

    monkeypatch.setattr(Change, "install", concurrent_creation)
    code, _, _ = ncg("new", "Assets/Race.asset", "--kind", "bt")
    assert code == 1 and (project / "Assets/Race.asset.meta").read_bytes() == b"concurrent"
    assert not (project / "Assets/Race.asset").exists()


def test_preserve_file_mode_on_replace(project):
    ws = Workspace(project)
    g = ws.graph("Sub_BT")
    path = project / g.loaded.slot.path
    path.chmod(0o640)
    g.nodes[0]["_name"] = "Renamed"
    ws.save(g)
    assert path.stat().st_mode & 0o777 == 0o640


def test_new_asset_only_inherits_script_and_version(ncg, project):
    from nodecanvas_cli.yamlscalar import find_scalar

    template = project / "Assets/Graphs/AFirst.asset"
    text = (project / "Assets/Graphs/Sub_BT.asset").read_text()
    text = text.replace("_version: 3.33", "_version: 3.41")
    text = text.replace("_comments: ", "_comments: 'first line\n      user secret'")
    text += "--- !u!114 &821\nMonoBehaviour:\n  m_Name: unrelatedAsset\n"
    template.write_text(text)
    name = "Orange #2"
    outpath = project / f"Assets/{name}.asset"
    code, _, err = ncg("new", outpath, "--kind", "bt")
    assert code == 0, err
    contents = outpath.read_text()
    assert contents.count("--- !u!") == 1 and "user secret" not in contents and "unrelatedAsset" not in contents
    assert "_version: 3.41" in contents
    name_span = find_scalar(contents.splitlines(), "m_Name")
    assert name_span.style != "plain" and name_span.value == name


def test_new_accepts_colons_in_string_and_json_values(ncg):
    code, _, err = ncg(
        "new",
        "Assets/Values.asset",
        "--kind",
        "bt",
        "--var",
        "Url:string=https://local:8000:pub",
        "--var",
        'Point:Vector2={"x":1,"y":4}',
    )
    assert code == 0, err
    text = ncg("vars", "Values")[1]
    assert "https://local:8000" in text and "pub" in text


def test_wrong_kind_cannot_redirect_exact_edit(ncg, project):
    damaged(project, "'{broken}'", name="Bot")
    path = project / "Assets/Graphs/Bot_BT.asset"
    before = path.read_bytes()
    code, _, err = ncg("extract", "Bot", "4", "Assets/Exact.asset")
    assert code == 1 and "Bot.asset" in err
    assert path.read_bytes() == before and not (project / "Assets/Exact.asset").exists()


def test_unsupported_external_serialization_fails_closed(ncg, project):
    path = project / "Assets/Graphs/Sub_BT.asset"
    path.write_text(
        path.read_text().replace("_externalSerializationFile: {fileID: 0}", "_externalSerializationFile: {fileID: 22}")
    )
    code, _, err = ncg("show", "Sub_BT")
    assert code == 1 and "external" in err


def test_unchanged_double_quoted_crlf_file_preserves_format(project):
    path = damaged(project, json.dumps('{ "nodes": [], "connections": [], "title":"\\u0411" }'))
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    f = UnityFile(path, "Invalid.asset")
    f.store(f.load(f.slots()[0]))
    assert f.to_bytes() == path.read_bytes()


def test_indented_object_table_is_never_lost(project):
    path = damaged(project, """'{"nodes":[],"connections":[]}'""")
    path.write_text(path.read_text().replace("_objectReferences: []", "_objectReferences:\n    - {fileID: 42}"))
    f = UnityFile(path, "Invalid.asset")
    loaded = f.load(f.slots()[0])
    assert loaded.refs[0].file_id == 42
    loaded.data["title"] = "changed"
    f.store(loaded)
    assert f.to_bytes().count(b"{fileID: 42}") == 1


def test_stale_graph_object_cannot_overwrite_second_save(project):
    from nodecanvas_cli.container import ContainerError

    ws = Workspace(project)
    stale = ws.graph("Bot_BT")
    ws.save(stale)
    latest = ws.graph("Bot_BT")
    latest.nodes[0]["_name"] = "New"
    ws.save(latest)
    stale.nodes[0]["_name"] = "Old"
    with pytest.raises(ContainerError, match="stale|changed"):
        ws.save(stale)
    assert Workspace(project).graph("Bot_BT").nodes[0]["_name"] == "New"


def test_copy_rejects_local_object_across_files(ncg, project):
    from nodecanvas_cli.container import ObjectRef

    ws = Workspace(project)
    g = ws.graph("Talk_DT")
    g.nodes[0]["statement"]["_audio"] = g.ref_index(ObjectRef(42))
    ws.save(g)
    code, _, err = ncg("new", "Assets/Local.asset", "--kind", "dt", "--from", "Talk_DT:0")
    assert code == 1 and "fileID 42" in err
    assert not (project / "Assets/Local.asset").exists()


def test_named_lint_returns_machine_readable_error(ncg, project):
    damaged(project, "'{bad}'")
    code, out, err = ncg("lint", "Invalid", "Bot_BT", "--json")
    assert code == 1 and any(
        i["code"] == "unreadable-graph" and i["graph"].endswith("Invalid.asset") for i in json.loads(out)
    ), err


@pytest.mark.parametrize(
    "field,value",
    [
        ("_comment", 5),
        ("_action", True),
        ("_variablesMap", [None]),
        ("_variablesMap", [{"_targetVariableID": []}]),
        ("_nestedBT", 3),
        ("_action", {"$type": "NodeCanvas.Tasks.Actions.ExecuteFunction_Multiplatform", "method": "bad"}),
        ("childWeights", {"key": 1}),
        ("_UID", ["bad"]),
        ("_position", {"x": True}),
    ],
)
def test_bad_node_field_does_not_abort_scan(ncg, project, field, value):
    node = {"$type": "NodeCanvas.BehaviourTrees.ProbabilitySelector", field: value}
    damaged(project, "'" + json.dumps({"nodes": [node]}) + "'")
    code, out, err = ncg("lint", "--json")
    assert code == 1 and field.lstrip("_") in err
    assert len([i for i in json.loads(out) if i["code"] == "unreadable-graph"]) == 1


def test_user_fields_do_not_turn_custom_objects_into_parameters(project):
    ws = Workspace(project)
    g = ws.graph("Sub_BT")
    data = {"$type": "Local.Options", "_type": 4, "_value": 24, "_id": 31, "method": "first"}
    g.nodes[1]["_action"]["options"] = data
    ws.save(g)
    assert Workspace(project).graph("Sub_BT").nodes[1]["_action"]["options"] == data


@pytest.mark.parametrize(
    "field,value",
    [
        ("$type", None),
        ("parameters", [42]),
        ("returnValue", 5),
        ("checkValue", "invalid"),
        ("_missingType", None),
    ],
)
def test_invalid_reflection_fields_reported_once(ncg, project, field, value):
    task = {"$type": "NodeCanvas.Tasks.Actions.ExecuteFunction_Multiplatform", field: value}
    damaged(project, "'" + json.dumps({"nodes": [{"_action": task}]}) + "'")
    code, out, err = ncg("lint", "--json")
    assert code == 1 and field in err
    assert len([i for i in json.loads(out) if i["code"] == "unreadable-graph"]) == 1


def test_unassigned_reflection_descriptor_preserves_long_form(ncg, project):
    ws = Workspace(project)
    g = ws.graph("Bot_BT")
    g.node("5")["_action"]["method"] = None
    g.node("1")["_condition"]["method"]["_baseInfo"] = None
    ws.save(g)
    code, out, _ = ncg("node", "Bot_BT", "5", "1")
    assert code == 0 and "ExecuteFunction" in out and "CheckProperty" in out
    assert ncg("show", "Bot_BT")[0] == 0


@pytest.mark.parametrize("key", ["_name", "_id", "$type", "duplicate_id"])
def test_transfers_require_unambiguous_variable_ids(ncg, project, key):
    ws = Workspace(project)
    sub = ws.graph("Sub_BT")
    if key == "duplicate_id":
        sub.variables["Alert"]["_id"] = sub.variables["Self"]["_id"]
    else:
        del sub.variables["Alert"][key]
    ws.save(sub)
    assert "invalid-variable" in ncg("lint", "Sub_BT", "--json")[1]
    graphs = project / "Assets/Graphs"
    before = {p: p.read_bytes() for p in graphs.iterdir()}
    for args in (
        ("new", "Assets/Graphs/New.asset", "--kind", "bt", "--from", "Sub_BT:0"),
        ("extract", "Sub_BT", "0", "Assets/Graphs/New.asset"),
        ("inline", "Bot_BT", "8"),
    ):
        code, _, err = ncg(*args, "--force")
        assert code == 1 and "cannot transfer variables" in err
        assert {p: p.read_bytes() for p in graphs.iterdir()} == before


def test_mismatched_node_id_cannot_retarget_edges(ncg, project):
    path = project / "Assets/Graphs/Sub_BT.asset"
    original = path.read_bytes().replace(b'"$id":"1"', b'"$id":"2"')
    path.write_bytes(original)
    ops = project / "ops.json"
    ops.write_text('[{"op":"layout"}]')
    code, _, err = ncg("apply", "Sub_BT", ops, "--force")
    assert code == 1 and "conflicting $id" in err
    assert path.read_bytes() == original


@pytest.mark.parametrize("key", ["_targetVariableID", "_targetSubGraphVariableID"])
def test_inline_rejects_a_stale_mapping(ncg, project, key):
    ws = Workspace(project)
    g = ws.graph("Bot_BT")
    g.nodes[8]["_variablesMap"][1][key] = "missing"
    ws.save(g)
    path = project / g.loaded.slot.path
    before = path.read_bytes()
    code, _, err = ncg("inline", "Bot_BT", 8, "--force")
    assert code == 1 and "mapping" in err
    assert path.read_bytes() == before


def test_inline_preserves_global_mapping(ncg, project):
    from nodecanvas_cli.owners import find_external_var

    ws = Workspace(project)
    g = ws.graph("Bot_BT")
    alarm = find_external_var(ws, g, "Global/Alarm")
    mapping = g.nodes[8]["_variablesMap"][1]
    mapping["_name"] = alarm["_name"]
    mapping["_targetVariableID"] = alarm["_id"]
    ws.save(g)
    code, _, err = ncg("inline", "Bot_BT", 8)
    assert code == 0, err
    result = Workspace(project).graph("Bot_BT")
    var = result.nodes[9]["_action"]["boolVariable"]
    assert var["_name"] == "Global/Alarm" and var["_targetVariableID"] == alarm["_id"]
    assert "Alert (Sub_BT)" not in result.variables


def test_invalid_actor_ids_block_copy(ncg, project):
    path = project / "Assets/Graphs/Talk_DT.asset"
    path.write_bytes(path.read_bytes().replace(b'"actor-guard"', b'["actor-guard"]'))
    code, _, err = ncg("new", "Assets/Copy.asset", "--kind", "dt", "--from", "Talk_DT:0")
    assert code == 1 and "actor._id" in err
    assert not (project / "Assets/Copy.asset").exists()


@pytest.mark.parametrize(
    "relative,issue",
    [("Assets/Graphs/Sub_BT.asset", "unreadable-file"), ("Assets/Game/Bot.cs", "unreadable-source")],
)
def test_transient_read_failure_cannot_poison_cache_or_partially_refactor(ncg, project, monkeypatch, relative, issue):
    denied = project / relative
    read_bytes = Path.read_bytes
    graph = project / "Assets/Graphs/Bot_BT.asset"
    before = read_bytes(graph)

    def read(path):
        if path == denied:
            raise PermissionError(13, "temporarily locked", str(path))
        return read_bytes(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", read)
        code, out, err = ncg("lint", "--json")
        assert code == 1 and relative in err
        assert [(i["graph"], i["code"]) for i in json.loads(out) if i["code"] == issue] == [(relative, issue)]
        code, _, err = ncg("refactor", "rename-member", "Bot.Attack", "Charge", "--force")
        assert code == 1 and "incomplete project scan" in err
        assert graph.read_bytes() == before

    assert issue not in ncg("lint", "--json")[1]
    assert "Bot.Attack" in ncg("refs", "Bot.Attack", "--json")[1]
    assert "Sub_BT" in ncg("list")[1]
    assert "Attack" in ncg("members", "Bot")[1]


def test_directory_read_failure_is_reported_once(ncg, project, monkeypatch):
    import os

    directory = project / "Assets/Prefabs"
    scandir = os.scandir

    def open_dir(path):
        if path == directory or path == str(directory):
            raise PermissionError(13, "temporarily locked", str(path))
        return scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", open_dir)
        code, out, err = ncg("lint", "--json")
        assert code == 1 and "Assets/Prefabs" in err
        failures = [i["graph"] for i in json.loads(out) if i["code"] == "unreadable-directory"]
        assert failures == ["Assets/Prefabs"]
        code, _, err = ncg("refactor", "rename-member", "Bot.Attack", "Charge", "--force")
        assert code == 1 and "incomplete project scan" in err
