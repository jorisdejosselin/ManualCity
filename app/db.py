"""Where the server keeps its data: SQLite files in DATA_DIR, or Postgres when DATABASE_URL is set.

Both offer the same small interface for accounts and sign-ins (SqliteDatabase and Session: query, execute,
transaction; SQL with ? placeholders). The library itself has an index per backend, see app.index.

In Postgres all accounts share the tables. Two things keep them apart: every query names the account, and
row-level security lets a transaction see only rows of the account it was opened for (Postgres.transaction).
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import psycopg
from psycopg_pool import ConnectionPool

POOL_SIZE = 10
POOL_WAIT = 5  # seconds a request waits for a connection
START_WAIT = 30  # seconds the server waits for the database at start
SCHEMA_LOCK = 7283105511

# No GIN index on words: @@ is not leakproof, so under row-level security Postgres would never use it. A search
# reads the pages of one account, found through the primary key.
POSTGRES_SCHEMA = """
CREATE TABLE IF NOT EXISTS manuals (
    user_id     TEXT NOT NULL CHECK (user_id <> ''),
    id          INTEGER NOT NULL,
    parent_id   INTEGER,
    title       TEXT NOT NULL,
    brand       TEXT NOT NULL DEFAULT '',
    model       TEXT NOT NULL DEFAULT '',
    category    TEXT NOT NULL DEFAULT '',
    notes       TEXT NOT NULL DEFAULT '',
    source_url  TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    filename    TEXT NOT NULL DEFAULT '',
    sha256      TEXT NOT NULL,
    size        BIGINT NOT NULL,
    pages       INTEGER NOT NULL,
    text_pages  INTEGER NOT NULL,
    outline     TEXT NOT NULL DEFAULT '',
    added_at    DOUBLE PRECISION NOT NULL,
    words       TSVECTOR NOT NULL DEFAULT '',
    PRIMARY KEY (user_id, id),
    UNIQUE (user_id, sha256)
);
CREATE TABLE IF NOT EXISTS pages (
    user_id   TEXT NOT NULL CHECK (user_id <> ''),
    manual_id INTEGER NOT NULL,
    page      INTEGER NOT NULL,
    text      TEXT NOT NULL,
    words     TSVECTOR NOT NULL,
    PRIMARY KEY (user_id, manual_id, page),
    FOREIGN KEY (user_id, manual_id) REFERENCES manuals (user_id, id) ON DELETE CASCADE
);
"""
# FORCE: the server connects as the owner of the tables, who is otherwise exempt.
ROW_SECURITY = """
ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS own_rows ON {table};
CREATE POLICY own_rows ON {table} USING (user_id = current_setting('app.user_id', true));
"""


class SqliteDatabase:
    """One SQLite file, shared by all threads."""

    def __init__(self, path: Path):
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode = WAL")

    def script(self, sql: str) -> None:
        with self._lock:
            self._db.executescript(sql)

    def query(self, sql: str, args: tuple = ()) -> list:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def execute(self, sql: str, args: tuple = ()) -> int:
        """Run a statement; returns how many rows it changed."""
        with self._lock:
            return self._db.execute(sql, args).rowcount

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def add_column(self, table: str, column: str, definition: str) -> None:
        with self._lock:
            if column not in {r["name"] for r in self._db.execute(f"PRAGMA table_info({table})")}:
                self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


class Row(tuple):
    """A Postgres row that, like sqlite3.Row, is read by position or by column name."""

    names: list[str]

    def keys(self) -> list[str]:
        return self.names

    def __getitem__(self, key):
        return tuple.__getitem__(self, self.names.index(key) if isinstance(key, str) else key)


def _row_factory(cursor: psycopg.Cursor):
    names = [c.name for c in cursor.description or ()]

    def make(values) -> Row:
        row = Row(values)
        row.names = names
        return row

    return make


def storable(value):
    """Postgres text holds neither NUL nor half a surrogate pair; PDFs and requests may contain both."""
    if not isinstance(value, str):
        return value
    return value.replace("\x00", "\ufffd").encode("utf-8", "replace").decode()


class Postgres:
    def __init__(self, url: str, shared: bool = False):
        """shared: several people's libraries live here, so refuse a role that row-level security does not hold."""
        self.pool = ConnectionPool(url, min_size=1, max_size=POOL_SIZE, timeout=POOL_WAIT, open=True,
                                   check=ConnectionPool.check_connection, kwargs={"row_factory": _row_factory})
        try:
            self.pool.wait(START_WAIT)
            with self.pool.connection() as conn:
                exempt = conn.execute("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
                                      ).fetchone()[0]
                if shared and exempt:
                    raise SystemExit("DATABASE_URL uses a superuser or a role with BYPASSRLS, for which Postgres does "
                                     "not keep accounts apart. Use an ordinary role that owns the database.")
                conn.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK,))
                conn.execute(POSTGRES_SCHEMA)
                for table in ("manuals", "pages"):
                    conn.execute(ROW_SECURITY.format(table=table))
        except BaseException:
            self.pool.close()
            raise

    @contextmanager
    def transaction(self, user_id: str = "") -> Iterator[psycopg.Connection]:
        """A transaction that sees the manuals of this user only; of nobody without one."""
        with self.pool.connection() as conn:
            act_as(conn, user_id)
            yield conn

    def close(self) -> None:
        self.pool.close()


def act_as(conn: psycopg.Connection, user_id: str) -> None:
    conn.execute("SELECT set_config('app.user_id', %s, true)", (user_id,))


class Session:
    """Postgres for one user (or, without one, for accounts and sign-ins). transaction() may be nested:
    the inner ones join the outer one of the same thread."""

    def __init__(self, postgres: Postgres, user_id: str = ""):
        self._postgres = postgres
        self._user_id = user_id
        self._local = threading.local()

    @contextmanager
    def transaction(self) -> Iterator[psycopg.Connection]:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            yield conn
            return
        with self._postgres.transaction(self._user_id) as conn:
            self._local.conn = conn
            try:
                yield conn
            finally:
                self._local.conn = None

    def _run(self, sql: str, args: tuple) -> tuple[list, int]:
        with self.transaction() as conn:
            cur = conn.execute(sql.replace("?", "%s"), [storable(a) for a in args] or None)
            return (cur.fetchall() if cur.description else []), cur.rowcount

    def script(self, sql: str) -> None:
        with self.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK,))
            conn.execute(sql)

    def query(self, sql: str, args: tuple = ()) -> list:
        return self._run(sql, args)[0]

    def execute(self, sql: str, args: tuple = ()) -> int:
        return self._run(sql, args)[1]

    def add_column(self, table: str, column: str, definition: str) -> None:
        self.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {definition}")


Database = SqliteDatabase | Session
