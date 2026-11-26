import threading

import pytest
from beets import plugins
from beets.util.lyrics import Lyrics
from fastapi.testclient import TestClient
from mediafile import MediaFile

from beets_api.app import create_app
from conftest import Env

SYNCED = "[00:01.00] placeholder line\n[00:05.00] another line"
PLAIN = "placeholder line\nanother line"


def make_env(tmp_path, monkeypatch, configured, write="yes"):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        f"directory: Music\nlibrary: library.db\nplugins: {configured}\n"
        f"lyrics:\n  auto: no\n  synced: yes\nimport:\n  copy: yes\n  autotag: no\n  write: {write}\n"
    )
    monkeypatch.setenv("BEETSDIR", str(home))
    monkeypatch.delenv("BEETS_API_DB", raising=False)
    monkeypatch.delenv("BEETS_API_IMPORT_PATHS", raising=False)
    monkeypatch.setenv("BEETS_API_TRASH_DIR", str(tmp_path / "trash"))
    # beets loads Plugins once per process, so each test starts with none.
    monkeypatch.setattr(plugins, "_instances", [])
    return Env(tmp_path, TestClient(create_app(), base_url="http://localhost"))


@pytest.fixture
def lyrics_env(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, "[lyrics]")
    with env.client:
        yield env


def finder(monkeypatch, by_title, gate=None):
    """Stand in for the lyrics sources: what each title finds."""
    [plugin] = [p for p in plugins.find_plugins() if p.name == "lyrics"]
    asked = []

    def find(item):
        asked.append(item.title)
        if gate:
            assert gate.wait(10)
        found = by_title.get(item.title)
        if isinstance(found, Exception):
            raise found
        return None if found is None else Lyrics(found, backend="test")

    monkeypatch.setattr(plugin, "find_lyrics", find)
    return asked


def start(env, album, headers=None):
    response = env.client.post(
        "/plugins/lyrics/fetches", json={"scope": "album", "query": f"id:{album.id}"}, headers=headers or {}
    )
    assert response.status_code == 202, response.text
    return response.json()


def done(env, op):
    return env.wait(f"/plugins/lyrics/fetches/{op['id']}", "completed", "failed")


def outcomes(op):
    return [i["outcome"] for i in op["result"]["items"]]


def test_plugins_reports_loaded_and_failed_plugins(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, "[lyrics, nosuchplugin]")
    with env.client:
        status = env.client.get("/plugins").json()
    assert status["lyrics"] == {"configured": True, "loaded": True, "error": None}
    assert status["nosuchplugin"]["configured"] is True
    assert status["nosuchplugin"]["loaded"] is False
    assert "nosuchplugin" in status["nosuchplugin"]["error"]
    assert "fetchart" not in status


def test_fetch_is_refused_without_the_plugin(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, "[]")
    with env.client:
        response = env.client.post("/plugins/lyrics/fetches", json={"scope": "item", "query": "id:1"})
    assert response.status_code == 409, response.text


def test_fetch_needs_a_query(lyrics_env):
    response = lyrics_env.client.post("/plugins/lyrics/fetches", json={"scope": "item", "query": " "})
    assert response.status_code == 422, response.text


def test_unknown_fetch(lyrics_env):
    assert lyrics_env.client.get("/plugins/lyrics/fetches/99").status_code == 404


def test_fetch_stores_reports_and_audits_each_item(lyrics_env, monkeypatch):
    env = lyrics_env
    album = env.seed_album(titles=("Synced", "Plain", "Had", "Missing", "Broken"))
    had = [i for i in album.items() if i.title == "Had"][0]
    had.lyrics = "already here"
    had.store()
    asked = finder(monkeypatch, {"Synced": SYNCED, "Plain": PLAIN, "Broken": ValueError("boom")})

    op = done(env, start(env, album, {"X-Beets-API-Client": "beets-web", "X-Beets-API-Actor": "alex"}))

    assert op["status"] == "completed"
    items = {i.title: i for i in env.lib.items()}
    assert {r["id"]: r["outcome"] for r in op["result"]["items"]} == {
        items["Synced"].id: "synced", items["Plain"].id: "plain", items["Had"].id: "had_lyrics",
        items["Missing"].id: "not_found", items["Broken"].id: "failed",
    }
    assert "Had" not in asked
    assert items["Synced"].lyrics == SYNCED
    assert items["Had"].lyrics == "already here"
    assert MediaFile(items["Synced"].filepath).lyrics == SYNCED
    entries = env.client.get("/audit", params={"operation_id": op["id"], "action": "item.lyrics"}).json()["results"]
    assert {e["target"] for e in entries} == {f"item:{items['Synced'].id}", f"item:{items['Plain'].id}"}
    entry = [e for e in entries if e["target"] == f"item:{items['Plain'].id}"][0]
    assert entry["changes"]["lyrics"] == {"old": "", "new": PLAIN}
    assert (entry["actor"], entry["client"]) == ("alex", "beets-web")


def test_a_failed_tag_write_is_reported(lyrics_env, monkeypatch):
    env = lyrics_env
    album = env.seed_album(titles=("Synced",))
    album.items()[0].filepath.unlink()
    finder(monkeypatch, {"Synced": SYNCED})
    [result] = done(env, start(env, album))["result"]["items"]
    assert (result["outcome"], result["write_failed"]) == ("synced", True)
    assert env.lib.items()[0].lyrics == SYNCED


def test_files_are_left_alone_when_beets_does_not_write(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, "[lyrics]", write="no")
    with env.client:
        album = env.seed_album(titles=("Plain",))
        finder(monkeypatch, {"Plain": PLAIN})
        [result] = done(env, start(env, album))["result"]["items"]
        assert (result["outcome"], result["write_failed"]) == ("plain", False)
        assert not MediaFile(env.lib.items()[0].filepath).lyrics


def test_an_item_another_fetch_has_is_skipped(lyrics_env, monkeypatch):
    env = lyrics_env
    album = env.seed_album(titles=("One",))
    gate = threading.Event()
    asked = finder(monkeypatch, {"One": PLAIN}, gate)
    first = start(env, album)
    second = done(env, start(env, album))
    assert outcomes(second) == ["in_another_fetch"]
    running = env.client.get(f"/plugins/lyrics/fetches/{first['id']}").json()
    assert (running["status"], outcomes(running)) == ("running", [None])
    gate.set()
    assert outcomes(done(env, first)) == ["plain"]
    assert asked == ["One"]


def test_a_finished_fetch_releases_its_items(lyrics_env, monkeypatch):
    env = lyrics_env
    album = env.seed_album(titles=("One",))
    finder(monkeypatch, {"One": ValueError("boom")})
    assert outcomes(done(env, start(env, album))) == ["failed"]
    assert outcomes(done(env, start(env, album))) == ["failed"]
