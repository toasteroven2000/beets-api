"""The API's own SQLite file: operations in progress, and the audit.

`operations` holds the changing state of Modifications and Imports.
`audit` is append-only: one Audit entry per change made to the Library,
written as it happens. Triggers refuse any UPDATE or DELETE on it.
`users` holds the Users that Audit entries and Imports point at.

The schema is changed only by appending to MIGRATIONS; `PRAGMA user_version`
records how many have run.
"""

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime

from .caller import Caller
from .users import Users

# Version 1, from before migrations existed, so IF NOT EXISTS: those databases
# already have it but no user_version. Separate statements, because executescript
# would commit the migration's transaction.
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS operations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    request TEXT NOT NULL,
    result TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at TEXT NOT NULL,
    client TEXT,
    actor TEXT,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    operation_id INTEGER,
    changes TEXT NOT NULL
)""",
    "CREATE INDEX IF NOT EXISTS audit_target ON audit (target)",
    """CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END""",
)
NO_UPDATE_TRIGGER = SCHEMA[3]


def _create_schema(conn: sqlite3.Connection) -> None:
    for statement in SCHEMA:
        conn.execute(statement)


def _actors_seen(conn: sqlite3.Connection) -> dict[str, str]:
    """Each Actor named before Users existed, with when it was first seen."""
    seen: dict[str, str] = {}

    def saw(actor, at):
        if actor is not None and (actor not in seen or at < seen[actor]):
            seen[actor] = at

    for actor, at in conn.execute("SELECT actor, recorded_at FROM audit"):
        saw(actor, at)
    for result, at in conn.execute("SELECT result, created_at FROM operations WHERE kind = 'import'"):
        result = json.loads(result)
        saw(result.get("actor"), at)
        for choice in result.get("choices", []):
            saw(choice.get("actor"), at)
    return seen


def _add_users(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE users ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " username TEXT NOT NULL UNIQUE,"
        " created_at TEXT NOT NULL)"
    )
    for actor, at in sorted(_actors_seen(conn).items(), key=lambda pair: pair[1]):
        conn.execute("INSERT INTO users (username, created_at) VALUES (?, ?)", (actor, at))
    ids = dict(conn.execute("SELECT username, id FROM users"))

    conn.execute("ALTER TABLE audit ADD COLUMN user_id INTEGER REFERENCES users (id)")
    conn.execute("CREATE INDEX audit_user ON audit (user_id)")
    # The one change ever made to existing Audit entries: linking them to their Users.
    conn.execute("DROP TRIGGER audit_no_update")
    conn.execute("UPDATE audit SET user_id = (SELECT id FROM users WHERE username = audit.actor)")
    conn.execute(NO_UPDATE_TRIGGER)

    for id_, result in conn.execute("SELECT id, result FROM operations WHERE kind = 'import'").fetchall():
        result = json.loads(result)
        if "actor" in result:
            result["user_id"] = ids.get(result["actor"])
        for choice in result.get("choices", []):
            choice["user_id"] = ids.get(choice.get("actor"))
        conn.execute("UPDATE operations SET result = ? WHERE id = ?", (json.dumps(result), id_))


MIGRATIONS = [
    _create_schema,
    _add_users,
]


def _migrate(path: str) -> None:
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        for number, migration in enumerate(MIGRATIONS[version:], version + 1):
            conn.execute("BEGIN IMMEDIATE")
            try:
                migration(conn)
                conn.execute(f"PRAGMA user_version = {number}")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise


AUDIT_SELECT = (
    "SELECT audit.*, users.username AS user_username FROM audit"
    " LEFT JOIN users ON users.id = audit.user_id"
)


def _audit_entry(row: sqlite3.Row) -> dict:
    entry = dict(row)
    user_id, username = entry.pop("user_id"), entry.pop("user_username")
    user = None if user_id is None else {"id": user_id, "username": username}
    return entry | {"user": user, "changes": json.loads(row["changes"])}


def _now() -> str:
    return datetime.now(UTC).isoformat()


class Progress:
    """Saves an operation's result as it changes, at most once per interval.

    The result holds the whole Preview, which can be megabytes, so saving it
    after every record applied made a big operation take quadratic time.
    `force` saves regardless, and is for status changes.
    """

    def __init__(self, store: "Store", id_: int, interval: float = 1.0):
        self.store = store
        self.id_ = id_
        self.interval = interval
        self.saved = float("-inf")  # so the first save is never skipped

    def save(self, status: str, result: dict, force: bool = False) -> None:
        now = time.monotonic()
        if force or now - self.saved >= self.interval:
            self.store.update(self.id_, status, result)
            self.saved = now


def _decode(row: sqlite3.Row) -> dict:
    op = dict(row)
    return op | {"request": json.loads(op["request"]), "result": json.loads(op["result"])}


class Store:
    def __init__(self, path: str):
        self.path = path
        _migrate(path)
        self.users = Users(path)

    def _execute(self, sql: str, *params) -> sqlite3.Cursor:
        with closing(sqlite3.connect(self.path)) as conn, conn:
            return conn.execute(sql, params)

    def create(self, kind: str, status: str, request: dict, result: dict) -> int:
        now = _now()
        return self._execute(
            "INSERT INTO operations (kind, status, request, result, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            kind, status, json.dumps(request), json.dumps(result), now, now,
        ).lastrowid

    def get(self, id_: int, kind: str) -> dict | None:
        with closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM operations WHERE id = ? AND kind = ?", (id_, kind)
            ).fetchone()
        return None if row is None else _decode(row)

    def page(
        self, kind: str, statuses: list[str], limit: int, offset: int
    ) -> tuple[int, list[dict]]:
        """Newest first."""
        where, params = "kind = ?", [kind]
        if statuses:
            where += f" AND status IN ({','.join('?' * len(statuses))})"
            params += statuses
        with closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            count_sql = f"SELECT count(*) FROM operations WHERE {where}"
            total = conn.execute(count_sql, params).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM operations WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return total, [_decode(row) for row in rows]

    def audit(
        self,
        action: str,
        target: str,
        changes,
        by: Caller,
        operation_id: int | None = None,
    ) -> dict:
        """Append an Audit entry made by a Caller, e.g. ("album.modify", "album:5", {...}, who)."""
        changes = asdict(changes) if is_dataclass(changes) else changes
        id_ = self._execute(
            "INSERT INTO audit (recorded_at, client, actor, user_id, action, target, operation_id, changes)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            _now(), by.client, by.actor, by.user_id, action, target, operation_id, json.dumps(changes),
        ).lastrowid
        return self.audit_entry(id_)

    def audit_page(
        self,
        limit: int,
        offset: int,
        target: str | None = None,
        actions: list[str] = (),
        operation_id: int | None = None,
        user_id: int | None = None,
    ) -> tuple[int, list[dict]]:
        """Newest first."""
        where, params = ["1"], []
        if actions:
            where.append(f"action IN ({','.join('?' * len(actions))})")
            params += actions
        filters = (("target", target), ("operation_id", operation_id), ("user_id", user_id))
        for column, value in filters:
            if value is not None:
                where.append(f"audit.{column} = ?")
                params.append(value)
        clause = " AND ".join(where)
        with closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            total = conn.execute(f"SELECT count(*) FROM audit WHERE {clause}", params).fetchone()[0]
            rows = conn.execute(
                f"{AUDIT_SELECT} WHERE {clause} ORDER BY audit.id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return total, [_audit_entry(row) for row in rows]

    def audit_entry(self, id_: int) -> dict | None:
        with closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(f"{AUDIT_SELECT} WHERE audit.id = ?", (id_,)).fetchone()
        return None if row is None else _audit_entry(row)

    def audit_entries(
        self, operation_id: int | None = None, targets: list[str] = ()
    ) -> list[dict]:
        """Every matching entry, oldest first: by Import or Modification, or by target."""
        where, params = ["1"], []
        if operation_id is not None:
            where.append("audit.operation_id = ?")
            params.append(operation_id)
        if targets:
            where.append(f"audit.target IN ({','.join('?' * len(targets))})")
            params += targets
        with closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"{AUDIT_SELECT} WHERE {' AND '.join(where)} ORDER BY audit.id", params
            ).fetchall()
        return [_audit_entry(row) for row in rows]

    def update(self, id_: int, status: str, result: dict) -> None:
        self._execute(
            "UPDATE operations SET status = ?, result = ?, updated_at = ? WHERE id = ?",
            status, json.dumps(result), _now(), id_,
        )

    def transition(self, id_: int, old: str, new: str) -> bool:
        """Change status only if it is still `old`, so a step can run only once."""
        return bool(self._execute(
            "UPDATE operations SET status = ?, updated_at = ? WHERE id = ? AND status = ?",
            new, _now(), id_, old,
        ).rowcount)

    def mark_interrupted(self, statuses: tuple[str, ...]) -> None:
        """Called at startup: nothing is still running in a new process."""
        marks = ",".join("?" * len(statuses))
        self._execute(
            f"UPDATE operations SET status = 'interrupted', updated_at = ?"
            f" WHERE status IN ({marks})",
            _now(), *statuses,
        )
