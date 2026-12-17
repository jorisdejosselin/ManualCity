"""Copy a server's SQLite data into an empty Postgres database:

    DATA_DIR=/data DATABASE_URL=postgresql://... python -m app.migrate

Stop the server first, so nothing changes during the copy. It is one transaction: all of it arrives, or
nothing. The SQLite files are only read, and stay where they are; the PDFs do not move. After this, start
the server with the same DATA_DIR and with DATABASE_URL set.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path

from app.accounts import SCHEMA as ACCOUNTS_SCHEMA
from app.auth import OWNER
from app.auth import SCHEMA as AUTH_SCHEMA
from app.db import Postgres, Session, act_as, storable
from app.index import STORED, PostgresIndex

AUTH_TABLES = {
    "users": ("id", "provider", "subject", "email", "name", "created_at", "last_seen"),
    "oauth_clients": ("client_id", "info", "created_at"),
    "oauth_codes": ("code", "data", "expires_at"),
    "oauth_tokens": ("token", "kind", "client_id", "scopes", "resource", "expires_at", "pair", "user_id"),
    "web_sessions": ("token", "expires_at", "user_id"),
}


class _OneTransaction:
    """Stands in for Postgres, so every library is written in the same transaction."""

    def __init__(self, conn):
        self.conn = conn

    @contextmanager
    def transaction(self, user_id: str = ""):
        act_as(self.conn, user_id)
        yield self.conn


def _read(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def _tables(db: sqlite3.Connection) -> set[str]:
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _libraries(data_dir: Path) -> dict[str, Path]:
    found = {OWNER: data_dir} if (data_dir / "manuals.db").exists() else {}
    return found | {p.parent.name: p.parent for p in sorted(data_dir.glob("users/*/manuals.db"))}


def _copy_auth(path: Path, conn, counts: dict[str, int]) -> None:
    db = _read(path)
    try:
        tables = _tables(db)
        for table, columns in AUTH_TABLES.items():
            counts[table] = 0
            if table not in tables:
                continue
            for row in db.execute(f"SELECT * FROM {table}").fetchall():
                values = {c: row[c] if c in row.keys() else OWNER for c in columns}  # user_id came with accounts
                conn.execute(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(['%s'] * len(columns))})",
                             [storable(v) for v in values.values()])
                counts[table] += 1
    finally:
        db.close()


def _copy_library(user_id: str, folder: Path, conn, counts: dict[str, int], say) -> None:
    index = PostgresIndex(Session(_OneTransaction(conn), user_id), user_id)
    db = _read(folder / "manuals.db")
    try:
        for row in db.execute("SELECT * FROM manuals ORDER BY id").fetchall():
            manual = {c: storable(row[c]) for c in STORED if c in row.keys()}
            pages = [storable(r[0]) for r in db.execute(
                "SELECT text FROM pages WHERE manual_id = ? ORDER BY page", (row["id"],))]
            index.insert(manual, pages)
            counts["manuals"] += 1
            counts["pages"] += len(pages) + bool(manual.get("description"))
            if not (folder / "files" / f"{row['id']}.pdf").exists():
                say(f"Note: the PDF of manual #{row['id']} of {user_id} is not in {folder / 'files'}.")
    finally:
        db.close()


def migrate(data_dir: Path, url: str, say=print) -> dict[str, int]:
    """Returns how many rows each table got."""
    libraries = _libraries(data_dir)
    auth = data_dir / "auth.db"
    if not libraries and not auth.exists():
        raise SystemExit(f"There is no ManualCity data in {data_dir}.")
    postgres = Postgres(url)
    tables = (*AUTH_TABLES, "manuals", "pages")
    try:
        with postgres.transaction() as conn:
            conn.execute(AUTH_SCHEMA)
            conn.execute(ACCOUNTS_SCHEMA)
            # To see everyone's rows, for the counts. Part of the transaction, so nobody else ever sees it like this.
            for table in ("manuals", "pages"):
                conn.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")

            def count() -> dict[str, int]:
                return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}

            full = [t for t, n in count().items() if n]
            if full:
                raise SystemExit(f"The Postgres database already has data in {', '.join(full)}; nothing was copied.")
            counts = dict.fromkeys(tables, 0)
            if auth.exists():
                _copy_auth(auth, conn, counts)
            for user_id, folder in libraries.items():
                known = conn.execute("SELECT 1 FROM users WHERE id = %s", (user_id,)).fetchone()
                if user_id != OWNER and not known:
                    say(f"Skipped {folder}: no account has that id.")
                    continue
                _copy_library(user_id, folder, conn, counts, say)
            arrived = count()
            if arrived != counts:
                raise SystemExit(f"The counts differ, so nothing was copied. Read: {counts}. Arrived: {arrived}.")
            for table in ("manuals", "pages"):
                conn.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    finally:
        postgres.close()
    return counts


if __name__ == "__main__":
    if not os.environ.get("DATABASE_URL"):
        sys.exit("Set DATABASE_URL to the Postgres database to copy to.")
    result = migrate(Path(os.environ.get("DATA_DIR", "data")), os.environ["DATABASE_URL"])
    print("Copied " + ", ".join(f"{n} {table}" for table, n in result.items()) + ".")
