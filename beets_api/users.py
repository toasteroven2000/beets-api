"""Users: the people beets-api knows, each with its own id.

A User is made the first time a request names them in `X-Beets-API-Actor`,
kept as its username, and is found by that exact value afterwards.
"""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime

from pydantic import BaseModel, Field


class User(BaseModel):
    """A person beets-api knows, made the first time a request names them in `X-Beets-API-Actor`."""

    id: int
    username: str = Field(description="The `X-Beets-API-Actor` value that names this User, matched exactly.")
    created_at: str = Field(
        description="When a request first named them, in UTC.", json_schema_extra={"format": "date-time"}
    )


class UserPage(BaseModel):
    """One page of Users, oldest first."""

    total: int = Field(description="How many Users there are in all.")
    limit: int
    offset: int
    results: list[User]


class Users:
    def __init__(self, path: str):
        self.path = path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def resolve(self, username: str) -> int:
        """The id of the User with this username, made if there is none yet."""
        find = "SELECT id FROM users WHERE username = ?"
        with closing(self._connect()) as conn, conn:
            if row := conn.execute(find, (username,)).fetchone():
                return row["id"]
            # OR IGNORE: another request may have made the same User meanwhile.
            conn.execute(
                "INSERT OR IGNORE INTO users (username, created_at) VALUES (?, ?)",
                (username, datetime.now(UTC).isoformat()),
            )
            return conn.execute(find, (username,)).fetchone()["id"]

    def get(self, id_: int) -> dict | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (id_,)).fetchone()
        return None if row is None else dict(row)

    def page(self, limit: int, offset: int, username: str | None = None) -> tuple[int, list[dict]]:
        """Oldest first; with a username, only the User with exactly that one."""
        where, params = ("WHERE username = ?", [username]) if username is not None else ("", [])
        with closing(self._connect()) as conn:
            total = conn.execute(f"SELECT count(*) FROM users {where}", params).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM users {where} ORDER BY id LIMIT ? OFFSET ?", [*params, limit, offset]
            ).fetchall()
        return total, [dict(r) for r in rows]

    def describe(self, ids) -> dict[int, dict]:
        """How each User is shown where it is referred to: `{id, username}`."""
        ids = sorted({i for i in ids if i is not None})
        if not ids:
            return {}
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT id, username FROM users WHERE id IN ({','.join('?' * len(ids))})", ids
            ).fetchall()
        return {r["id"]: dict(r) for r in rows}
