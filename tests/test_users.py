import json
import sqlite3
from contextlib import closing

import pytest

from beets_api.store import SCHEMA, Store
from conftest import make_album_files
from test_actor import PNG, answer, as_, entries, start


def users(env):
    return env.client.get("/ext/users").json()


def test_the_first_change_makes_a_user_and_later_ones_reuse_it(env):
    album = env.seed_album()
    env.client.put(f"/albums/{album.id}/art", content=PNG, headers=as_("alice"))
    env.client.delete(f"/albums/{album.id}/art", headers=as_("alice"))
    listed = users(env)
    assert listed["total"] == 1
    (alice,) = listed["results"]
    assert alice.keys() == {"id", "username", "created_at"} and alice["username"] == "alice"
    assert [e["user"] for e in entries(env)] == [{"id": alice["id"], "username": "alice"}] * 2
    assert all(e["actor"] == "alice" for e in entries(env))


def test_each_username_is_its_own_user(env):
    album = env.seed_album()
    for actor in ("alice", "Alice", "  alice  "):
        env.client.put(f"/albums/{album.id}/art", content=PNG, headers=as_(actor))
    assert sorted(u["username"] for u in users(env)["results"]) == ["Alice", "alice"]


def test_without_an_actor_there_is_no_user(env):
    album = env.seed_album()
    env.client.put(f"/albums/{album.id}/art", content=PNG)
    assert entries(env)[0]["user"] is None
    assert users(env)["total"] == 0


def test_reading_does_not_make_a_user(env):
    env.client.get("/audit", headers=as_("alice"))
    assert users(env)["total"] == 0


def test_one_user_by_id(env):
    album = env.seed_album()
    env.client.put(f"/albums/{album.id}/art", content=PNG, headers=as_("alice"))
    (alice,) = users(env)["results"]
    assert env.client.get(f"/ext/users/{alice['id']}").json() == alice
    assert env.client.get("/ext/users/9999").status_code == 404


def test_audit_filters_by_user(env):
    album = env.seed_album()
    env.client.put(f"/albums/{album.id}/art", content=PNG, headers=as_("alice"))
    env.client.delete(f"/albums/{album.id}/art", headers=as_("bob"))
    bob = next(u for u in users(env)["results"] if u["username"] == "bob")
    assert [e["action"] for e in entries(env, user_id=bob["id"])] == ["art.remove"]
    assert entries(env, user_id=9999) == []


def test_a_user_is_found_by_exact_username(env):
    album = env.seed_album()
    for actor in ("alice", "Alice"):
        env.client.put(f"/albums/{album.id}/art", content=PNG, headers=as_(actor))
    found = env.client.get("/ext/users", params={"username": "alice"}).json()
    assert (found["total"], [u["username"] for u in found["results"]]) == (1, ["alice"])
    assert env.client.get("/ext/users", params={"username": "nobody"}).json()["results"] == []


def test_audit_has_no_actor_filter(env):
    album = env.seed_album()
    env.client.put(f"/albums/{album.id}/art", content=PNG, headers=as_("alice"))
    # Filter by user_id instead; an unknown parameter is ignored, not used to filter.
    assert len(entries(env, actor="nobody")) == 1


@pytest.fixture
def source(env):
    make_album_files(str(env.tmp_path / "incoming" / "a"))
    return str(env.tmp_path / "incoming")


def test_an_import_shows_who_started_it_and_who_chose(env, source):
    id_ = start(env, source)
    answer(env, id_, "bob", "asis")
    done = env.wait(f"/imports/{id_}", "completed")
    ids = {u["username"]: u["id"] for u in users(env)["results"]}
    assert done["result"]["user"] == {"id": ids["alice"], "username": "alice"}
    assert [c["user"] for c in done["result"]["choices"]] == [{"id": ids["bob"], "username": "bob"}]
    (entry,) = entries(env, operation_id=id_)
    assert entry["user"]["id"] == ids["bob"]


def test_a_user_shown_on_an_import_is_not_saved_into_it(env, source):
    id_ = start(env, source)
    answer(env, id_, "bob", "asis")
    env.wait(f"/imports/{id_}", "completed")
    env.undo(id_, **as_("carol"))
    with closing(sqlite3.connect(env.client.app.state.store.path)) as conn:
        (result,) = conn.execute("SELECT result FROM operations WHERE id = ?", (id_,)).fetchone()
    result = json.loads(result)
    assert "user" not in result and "user" not in result["choices"][0]
    assert result["choices"][0]["user_id"] is not None


# ---- Databases from before Users ----

def old_database(path):
    """A database as beets-api made it before migrations: version 1, without user_version."""
    with closing(sqlite3.connect(path)) as conn, conn:
        for statement in SCHEMA:
            conn.execute(statement)
        audit = "INSERT INTO audit (recorded_at, client, actor, action, target, operation_id, changes)" \
                " VALUES (?, 'web', ?, ?, ?, ?, '{}')"
        conn.execute(audit, ("2026-11-02T00:00:00+00:00", "bob", "album.import", "album:1", 1))
        conn.execute(audit, ("2026-11-03T00:00:00+00:00", None, "art.upload", "album:1", None))
        conn.execute(audit, ("2026-11-04T00:00:00+00:00", "bob", "art.remove", "album:1", None))
        result = {"actor": "alice", "choices": [{"action": "asis", "actor": "bob"},
                                                {"action": "skip", "actor": "carol"}]}
        conn.execute(
            "INSERT INTO operations (kind, status, request, result, created_at, updated_at)"
            " VALUES ('import', 'completed', '{}', ?, ?, ?)",
            (json.dumps(result), "2026-11-01T00:00:00+00:00", "2026-11-02T00:00:00+00:00"),
        )


def test_migrating_makes_a_user_for_everyone_named_before(tmp_path):
    path = str(tmp_path / "old.db")
    old_database(path)
    store = Store(path)
    _, made = store.users.page(10, 0)
    # Each is made as of when it was first named; for bob, a Choice before his audit entries.
    assert {u["username"]: u["created_at"] for u in made} == dict.fromkeys(
        ("alice", "bob", "carol"), "2026-11-01T00:00:00+00:00"
    )
    ids = {u["username"]: u["id"] for u in made}
    assert [(e["actor"], e["user"]) for e in store.audit_entries()] == [
        ("bob", {"id": ids["bob"], "username": "bob"}),
        (None, None),
        ("bob", {"id": ids["bob"], "username": "bob"}),
    ]
    result = store.get(1, "import")["result"]
    assert result["user_id"] == ids["alice"]
    assert [c["user_id"] for c in result["choices"]] == [ids["bob"], ids["carol"]]


def test_the_audit_stays_append_only_after_migrating(tmp_path):
    path = str(tmp_path / "old.db")
    old_database(path)
    Store(path)
    with closing(sqlite3.connect(path)) as conn:
        for sql in ("UPDATE audit SET user_id = NULL", "DELETE FROM audit"):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(sql)


def test_migrating_runs_once(tmp_path):
    path = str(tmp_path / "old.db")
    old_database(path)
    Store(path)
    Store(path)
    assert Store(path).users.page(10, 0)[0] == 3


def schema(path):
    with closing(sqlite3.connect(path)) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        return version, sorted(conn.execute("SELECT type, name, sql FROM sqlite_master"))


def test_a_migrated_database_ends_up_like_a_new_one(tmp_path):
    old, new = str(tmp_path / "old.db"), str(tmp_path / "new.db")
    old_database(old)
    Store(old)
    Store(new)
    assert schema(old) == schema(new)


def test_the_api_docs_describe_users(env):
    docs = env.client.get("/openapi.json").json()
    schemas = docs["components"]["schemas"]
    assert set(schemas["User"]["properties"]) == {"id", "username", "created_at"}
    assert schemas["UserPage"]["properties"]["results"]["items"] == {"$ref": "#/components/schemas/User"}

    def body(path, status):
        return docs["paths"][path]["get"]["responses"][status]["content"]["application/json"]["schema"]

    assert body("/ext/users", "200")["$ref"].endswith("/UserPage")
    assert body("/ext/users/{id_}", "200")["$ref"].endswith("/User")
    assert "404" in docs["paths"]["/ext/users/{id_}"]["get"]["responses"]
