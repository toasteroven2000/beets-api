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


def make_env(tmp_path, monkeypatch, configured, write="yes", lyrics=""):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        f"directory: Music\nlibrary: library.db\nplugins: {configured}\n"
        f"lyrics:\n  auto: no\n  synced: yes\n{lyrics}import:\n  copy: yes\n  autotag: no\n  write: {write}\n"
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


def refetch(env, album):
    response = env.client.post(
        "/plugins/lyrics/fetches", json={"scope": "album", "query": f"id:{album.id}", "force": True}
    )
    assert response.status_code == 202, response.text
    return done(env, response.json())


def with_lyrics(env, **by_title):
    album = env.seed_album(titles=tuple(by_title))
    for item in album.items():
        item.lyrics = by_title[item.title]
        item.store()
    return album


def lyrics_audit(env, op):
    return env.client.get("/audit", params={"operation_id": op["id"], "action": "item.lyrics"}).json()["results"]


def test_a_forced_fetch_replaces_lyrics(lyrics_env, monkeypatch):
    env = lyrics_env
    album = with_lyrics(env, Better="old words", Newer="[00:01.00] old words")
    asked = finder(monkeypatch, {"Better": SYNCED, "Newer": SYNCED})
    op = refetch(env, album)
    assert sorted(asked) == ["Better", "Newer"]
    assert outcomes(op) == ["synced", "synced"]
    assert [i.lyrics for i in env.lib.items()] == [SYNCED, SYNCED]
    assert MediaFile(env.lib.items()[0].filepath).lyrics == SYNCED
    old = {e["changes"]["lyrics"]["old"] for e in lyrics_audit(env, op)}
    assert old == {"old words", "[00:01.00] old words"}


@pytest.mark.parametrize("fallback", ["", "  fallback: no lyrics here\n"])
def test_a_forced_fetch_keeps_lyrics_when_nothing_better_is_found(tmp_path, monkeypatch, fallback):
    env = make_env(tmp_path, monkeypatch, "[lyrics]", lyrics=fallback)
    with env.client:
        album = with_lyrics(env, Missing="old words", Synced=SYNCED)
        before = {i.title: MediaFile(i.filepath).lyrics for i in env.lib.items()}
        finder(monkeypatch, {"Synced": PLAIN})
        op = refetch(env, album)
        assert outcomes(op) == ["unchanged", "unchanged"]
        items = {i.title: i for i in env.lib.items()}
        assert (items["Missing"].lyrics, items["Synced"].lyrics) == ("old words", SYNCED)
        assert items["Synced"].get("lyrics_backend") is None
        assert {i.title: MediaFile(i.filepath).lyrics for i in items.values()} == before
        assert lyrics_audit(env, op) == []


def test_a_forced_fetch_that_finds_the_same_lyrics_changes_nothing(lyrics_env, monkeypatch):
    env = lyrics_env
    album = with_lyrics(env, Same=PLAIN)
    finder(monkeypatch, {"Same": PLAIN})
    op = refetch(env, album)
    assert outcomes(op) == ["unchanged"]
    assert lyrics_audit(env, op) == []


def test_a_forced_fetch_looks_up_items_without_lyrics_too(lyrics_env, monkeypatch):
    env = lyrics_env
    album = env.seed_album(titles=("New", "Gone"))
    finder(monkeypatch, {"New": PLAIN})
    assert outcomes(refetch(env, album)) == ["plain", "not_found"]
