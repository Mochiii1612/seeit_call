"""The dashboard's Postgres access. Two ways in, both one transaction:

    async with db.workspace(workspace_id, user_id) as q:      # the pages: one workspace
        await q.all("SELECT name FROM employees WHERE workspace_id = %(ws)s")
    async with db.identity(user_id) as q:                     # sign-in: no workspace yet
        await q.one("SELECT id FROM users WHERE phone = %(phone)s", phone=phone)

A workspace transaction sets app.workspace_id for itself only (set_config(..., true)), and
row-level security (migrations/0001) then hides every other workspace's rows. On top of that,
every query in it must bind %(ws)s, which it fills in: a query that does not name its
workspace is refused before it is sent (UnscopedQuery), so it fails in a test rather than
leaning on the database alone.

The settings are transaction-local, so a pooled connection never carries one workspace's
context into the next request.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

WORKSPACE_PARAM = "%(ws)s"


class UnscopedQuery(ValueError):
    """A workspace query that does not bind %(ws)s."""


class _Tx:
    def __init__(self, conn) -> None:
        self.conn = conn

    def _prepare(self, sql: str, params: dict) -> tuple[str, dict]:
        return sql, params

    async def one(self, sql: str, **params) -> dict | None:
        sql, params = self._prepare(sql, params)
        cur = await self.conn.execute(sql, params)
        return await cur.fetchone()

    async def all(self, sql: str, **params) -> list[dict]:
        sql, params = self._prepare(sql, params)
        cur = await self.conn.execute(sql, params)
        return await cur.fetchall()

    async def execute(self, sql: str, **params) -> int:
        """Runs a statement; returns how many rows it touched."""
        sql, params = self._prepare(sql, params)
        cur = await self.conn.execute(sql, params)
        return cur.rowcount


class Identity(_Tx):
    """No workspace: users, sign-in codes, sessions, and the signed-in user's own memberships."""


class Scoped(_Tx):
    """One workspace. Every query must bind %(ws)s; it is filled in here."""

    def __init__(self, conn, workspace_id: uuid.UUID, user_id: uuid.UUID | None) -> None:
        super().__init__(conn)
        self.workspace_id = workspace_id
        self.user_id = user_id

    def _prepare(self, sql: str, params: dict) -> tuple[str, dict]:
        if WORKSPACE_PARAM not in sql:
            raise UnscopedQuery(f"a workspace query must bind {WORKSPACE_PARAM}: {sql.strip()[:80]!r}")
        if "ws" in params:
            raise UnscopedQuery("the workspace comes from the transaction, not from the caller")
        return sql, {**params, "ws": self.workspace_id}


class Database:
    def __init__(self, url: str, *, min_size: int = 1, max_size: int = 5) -> None:
        self.pool = AsyncConnectionPool(url, min_size=min_size, max_size=max_size, open=False, timeout=5,
                                        kwargs={"row_factory": dict_row, "autocommit": False},
                                        check=AsyncConnectionPool.check_connection)

    async def open(self) -> None:
        await self.pool.open(wait=False)

    async def close(self) -> None:
        await self.pool.close()

    @asynccontextmanager
    async def _transaction(self, workspace_id=None, user_id=None):
        async with self.pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.workspace_id', %s, true), set_config('app.user_id', %s, true)",
                                   (str(workspace_id) if workspace_id else "", str(user_id) if user_id else ""))
                yield conn

    @asynccontextmanager
    async def identity(self, user_id: uuid.UUID | None = None):
        async with self._transaction(None, user_id) as conn:
            yield Identity(conn)

    @asynccontextmanager
    async def workspace(self, workspace_id: uuid.UUID, user_id: uuid.UUID | None):
        if not workspace_id:
            raise UnscopedQuery("no workspace given")
        async with self._transaction(workspace_id, user_id) as conn:
            yield Scoped(conn, workspace_id, user_id)

    @asynccontextmanager
    async def new_workspace(self, user_id: uuid.UUID):
        """A transaction for making a workspace: a fresh id is the current workspace (the only
        one row-level security lets it insert), and one user makes one at a time."""
        if not user_id:
            raise UnscopedQuery("a new workspace needs the user making it")
        workspace_id = uuid.uuid4()
        async with self._transaction(workspace_id, user_id) as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('new-workspace:' || %s))", (str(user_id),))
            yield Scoped(conn, workspace_id, user_id)

    async def ping(self) -> bool:
        try:
            async with self.pool.connection(timeout=2) as conn:
                await conn.execute("SELECT 1")
            return True
        except Exception:
            return False
