"""Cache consistency and precision of project-wide reference searches."""

import json
import os

import pytest

from nodecanvas_cli.container import UnityFile
from nodecanvas_cli.project import Cache, Project
from nodecanvas_cli.workspace import Workspace


def test_warm_reference_search_does_not_parse_graphs(ncg, monkeypatch):
    def unexpected(*args):
        pytest.fail("unchanged graph parsed")

    first = ncg("refs", "Bot.Attack")
    assert first[0] == 0 and "@Self.Attack" in first[1]
    monkeypatch.setattr(UnityFile, "load", unexpected)
    assert ncg("refs", "Bot.Attack") == first
    assert "Alert" in ncg("refs", "$Alert", "--json")[1]
    assert "Cooldown" in ncg("refs", "Cooldown", "--kind", "type", "--json")[1]


def test_reference_search_invalidation(ncg, project):
    assert "Bot.Attack" in ncg("refs", "Bot.Attack", "--json")[1]
    path = project / "Assets/Graphs/Bot_BT.asset"
    prev = path.stat()
    path.write_bytes(path.read_bytes().replace(b"Bot|Attack", b"Bot|Charge"))
    os.utime(path, ns=(prev.st_atime_ns, prev.st_mtime_ns))
    assert not json.loads(ncg("refs", "Bot.Attack", "--json")[1])
    assert "Bot.Charge" in ncg("refs", "Bot.Charge", "--json")[1]
    path.unlink()
    assert not json.loads(ncg("refs", "Bot.Charge", "--json")[1])


def test_rendered_search_reacts_to_subgraph_changes(ncg, project):
    assert "Alert→$Alert" in ncg("refs", "Sub_BT")[1]
    path = project / "Assets/Graphs/Sub_BT.asset"
    path.write_bytes(path.read_bytes().replace(b"Alert", b"Signal"))
    assert "Signal→$Alert" in ncg("refs", "Sub_BT")[1]


def test_fully_qualified_member_is_exact(ncg):
    assert "Bot.Attack" in ncg("refs", "Demo.Game.Bot.Attack", "--json")[1]
    assert json.loads(ncg("refs", "Other.Bot.Attack", "--json")[1]) == []


def test_only_real_subgraphs_are_indexed(ncg, project):
    ws = Workspace(project)
    g = ws.graph("Bot_BT")
    g.nodes[0]["_counter"] = {"_value": 1}
    g.nodes[8]["_subTree"]["_type"] = g.type
    ws.save(g)
    for query in ("Sub_BT", "Sub_BT.asset", "Assets/Graphs/Sub_BT.asset"):
        rows = json.loads(ncg("refs", query, "--json", "--kind", "graph")[1])
        assert [r["at"] for r in rows if r.get("graph", "").endswith("Bot_BT.asset")] == ["#8"]


def test_disabled_cache_is_not_read(project, monkeypatch):
    cache = Cache(project, "test")
    stat = project.stat()
    cache.put("x", stat, 42)
    cache.save()
    assert Cache(project, "test").get("x", stat) == 42
    monkeypatch.setenv("NODECANVAS_CLI_NO_CACHE", "1")
    assert Cache(project, "test").get("x", stat) is None


def test_bad_cache_recovers(project):
    cache = Cache(project, "test")
    cache.path.parent.mkdir(parents=True, exist_ok=True)
    for data in ("[]", "null", '{"entries":null}', "garbage"):
        cache.path.write_text(data)
        assert Cache(project, "test").get("x", project.stat()) is None


def test_symlink_cycle_in_assets_scanned_once(project):
    (project / "Assets/Game/link").symlink_to(project / "Assets", target_is_directory=True)
    paths = list(Project(project).iter_files((".asset",)))
    assert len(paths) == len({p.resolve() for p in paths}) == 7


def test_warm_search_never_opens_graph_files(ncg, monkeypatch):
    first = ncg("refs", "Bot.Attack")

    def unexpected(*args):
        pytest.fail("unchanged graph file opened")

    monkeypatch.setattr(UnityFile, "__init__", unexpected)
    assert ncg("refs", "Bot.Attack") == first


def test_search_updates_descriptions_after_csharp_edits(ncg, project):
    args = ("refs", "Bot.Attack")
    before = ncg(*args)[1]
    assert "@Self.Attack($Target)" in before
    cs = project / "Assets/Game/Bot.cs"
    cs.write_text(
        cs.read_text().replace("public void Attack(", "public void Attack(Vector3 p) {}\n        public void Attack(")
    )
    after = ncg(*args)[1]
    assert "Attack‹Unit›" in after and before != after


def test_warm_graph_search_skips_parsing_reference_lists(ncg, monkeypatch):
    args = ("refs", "Sub_BT")
    first = ncg(*args)
    assert first[0] == 0 and "Sub_BT" in first[1]

    def unexpected(*args):
        pytest.fail("unchanged referencing graph parsed")

    monkeypatch.setattr(UnityFile, "load", unexpected)
    assert ncg(*args) == first


def test_partial_reference_cache_rows_are_rebuilt(ncg, project):
    args = ("refs", "Bot.Attack")
    expected = ncg(*args)
    key = "Assets/Graphs/Bot_BT.asset"
    for malformed in ({"unexpected": 1}, {"owners": [["#0"]]}, {"owners": [None]}, {"descriptions": None}):
        cache = Cache(project, "references-v1")
        stat = (project / key).stat()
        data = cache.get(key, stat)
        data.update(malformed)
        cache.put(key, stat, data)
        cache.save()
        assert ncg(*args) == expected


def test_owner_bindings_refresh_without_touching_graph(ncg, project, monkeypatch):
    args = ("refs", "Home dist")
    before = ncg(*args)
    assert "$Home dist = $Patience" in before[1]
    assert "$Home dist = $Patience" in ncg("why", "Patrol_BT", "2")[1]
    assert "$World/Panic!" in ncg("refs", "World/Panic")[1]

    def unexpected(*args):
        pytest.fail("unchanged referencing graph parsed")

    with monkeypatch.context() as patch:
        patch.setattr(UnityFile, "load", unexpected)
        assert ncg(*args) == before

    path = project / "Assets/Prefabs/Guard.prefab"
    text = path.read_text()
    path.write_text(text.replace("_blackboard: {fileID: 1004}", "_blackboard: {fileID: 0}"))
    assert "$Home dist!" in ncg(*args)[1]
    path.write_text(text)
    assert ncg(*args) == before


def test_expanded_graph_resolves_its_own_blackboard(ncg, project):
    path = project / "ops.json"
    path.write_text(json.dumps([{"op": "subgraph-set", "node": 8, "graph": "Patrol_BT"}]))
    code, _, err = ncg("apply", "Bot_BT", path)
    assert code == 0, err
    code, out, err = ncg("show", "Bot_BT", "--expand")
    assert code == 0, err
    assert "$Home dist = $Patience" in out and "$World/Panic!" in out


def test_cached_subgraph_search_follows_local_ids(ncg, project):
    args = ("refs", "Sub_BT", "--kind", "graph", "--json")
    assert len(json.loads(ncg(*args)[1])) == 2
    path = project / "Assets/Graphs/Sub_BT.asset"
    text = path.read_text()
    path.write_text(text.replace("&11400000", "&11400001"))
    assert json.loads(ncg(*args)[1]) == []
    path.write_text(text)
    assert len(json.loads(ncg(*args)[1])) == 2


def test_incomplete_slot_cache_is_rebuilt(ncg, project):
    args = ("list", "--json")
    expected = ncg(*args)
    assert "Sentry" in expected[1]
    key = "Assets/Prefabs/Sentry.prefab"
    for damage in ([], None, {"owner": ["not", "a", "name"]}, {"graph_key": "_other"}, {"doc_end": -1}):
        cache = Cache(project, "slots-v1")
        stat = (project / key).stat()
        row = cache.get(key, stat)[0]
        value = [dict(row, **damage)] if isinstance(damage, dict) else damage
        cache.put(key, stat, value)
        cache.save()
        assert ncg(*args) == expected
