"""The index of one library: what each manual is, the text of its pages, and full-text search over them.

SqliteIndex keeps it in the library's own manuals.db with FTS5. PostgresIndex keeps it in tables that all
accounts share. Both cut text into words the same way (letters and digits, without case or accents), match
the beginning of words, and mark hits in a snippet with [[ and ]].
"""

from __future__ import annotations

import math
import re
import sqlite3
import threading
import unicodedata
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from pathlib import Path

from app.db import Session

FIELDS = ("title", "brand", "model", "category", "notes", "source_url", "description")
COLUMNS = ("id", *FIELDS, "parent_id", "filename", "size", "pages", "text_pages", "added_at")
STORED = (*COLUMNS, "sha256", "outline")
META = ("title", "brand", "model", "category", "notes")  # the fields that name a manual in a search
SNIPPET_WORDS = 24
MAX_QUERY_WORDS = 20

SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS manuals (
    id          INTEGER PRIMARY KEY,
    title       TEXT NOT NULL,
    brand       TEXT NOT NULL DEFAULT '',
    model       TEXT NOT NULL DEFAULT '',
    category    TEXT NOT NULL DEFAULT '',
    notes       TEXT NOT NULL DEFAULT '',
    source_url  TEXT NOT NULL DEFAULT '',
    filename    TEXT NOT NULL DEFAULT '',
    sha256      TEXT NOT NULL UNIQUE,
    size        INTEGER NOT NULL,
    pages       INTEGER NOT NULL,
    text_pages  INTEGER NOT NULL,
    outline     TEXT NOT NULL DEFAULT '',
    added_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS pages (
    manual_id INTEGER NOT NULL REFERENCES manuals(id) ON DELETE CASCADE,
    page      INTEGER NOT NULL,
    text      TEXT NOT NULL,
    PRIMARY KEY (manual_id, page)
);
CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
    text, manual_id UNINDEXED, page UNINDEXED,
    tokenize = 'unicode61 remove_diacritics 2'
);
CREATE VIRTUAL TABLE IF NOT EXISTS manuals_fts USING fts5(
    title, brand, model, category, notes, manual_id UNINDEXED,
    tokenize = 'unicode61 remove_diacritics 2'
);
"""


# ---- words ---------------------------------------------------------------------------------------

_WORD = re.compile(r"(?:[^\W_][\u0300-\u036f]*)+")


def _fold(word: str) -> str:
    """Lower case without accents, so "Geräte" and "gerate" are the same word."""
    if word.isascii():
        return word.lower()
    return "".join(c for c in unicodedata.normalize("NFD", word.lower()) if unicodedata.category(c) != "Mn")


def words_of(text: str) -> list[str]:
    return [w for w in (_fold(m.group()) for m in _WORD.finditer(text)) if w]


def snippet(text: str, words: list[str]) -> str:
    """The part of a page where most of the searched words are, with the hits marked."""
    spans = [(m.start(), m.end(), _fold(m.group())) for m in _WORD.finditer(text)]
    hits = {i: {w for w in words if word.startswith(w)} for i, (_, _, word) in enumerate(spans)}
    hits = {i: found for i, found in hits.items() if found}
    if not hits:
        return ""
    first, most = 0, 0
    for i in hits:
        near = set().union(*(found for j, found in hits.items() if i <= j < i + SNIPPET_WORDS))
        if len(near) > most:
            first, most = i, len(near)
    last = max(j for j in hits if first <= j < first + SNIPPET_WORDS)
    start = max(0, min(first - (SNIPPET_WORDS - (last - first + 1)) // 2, len(spans) - SNIPPET_WORDS))
    end = min(len(spans), start + SNIPPET_WORDS)
    out, at = [], 0 if start == 0 else spans[start][0]
    for i in range(start, end):
        a, b, _ = spans[i]
        out += [text[at:a], f"[[{text[a:b]}]]" if i in hits else text[a:b]]
        at = b
    return ("" if start == 0 else " … ") + "".join(out) + (text[at:] if end == len(spans) else " … ")


def fts_query(words: list[str], any_word: bool = False) -> str:
    """A safe FTS5 query: each word as the beginning of a word."""
    return (" OR " if any_word else " ").join(f'"{w}"*' for w in words)


def ts_query(words: list[str], any_word: bool = False) -> str:
    """The same as a Postgres tsquery. Words are letters and digits only, so quoting them is enough."""
    return (" | " if any_word else " & ").join(f"'{w[:MAX_WORD]}':*" for w in words)


MAX_WORD = 200  # characters; Postgres takes words up to 2046 bytes
MAX_VECTOR = 400_000  # characters of distinct words per page; Postgres takes a tsvector up to 1 MB


def ts_vector(text: str) -> str:
    """A Postgres tsvector literal made of words_of, so Postgres does not cut up text in its own way
    (it would keep "SMV4/01" and "1.5" whole)."""
    places: dict[str, list[str]] = {}
    room = MAX_VECTOR
    for i, word in enumerate(words_of(text), start=1):
        word = word[:MAX_WORD]
        if word not in places:
            room -= len(word)
            if room < 0:
                break
            places[word] = []
        if len(places[word]) < 255 and i < 16384:
            places[word].append(str(i))
    return " ".join(f"'{w}'" + (":" + ",".join(p) if p else "") for w, p in places.items())


# ---- SQLite --------------------------------------------------------------------------------------

class SqliteIndex:
    """One SQLite connection, shared by all threads. SQLite mixes up results when two use it at once, so every
    read and every transaction holds the lock."""

    def __init__(self, path: Path):
        self._lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.executescript(SQLITE_SCHEMA)
        columns = {r["name"] for r in self.db.execute("PRAGMA table_info(manuals)")}
        with self.db:
            if "parent_id" not in columns:
                self.db.execute("ALTER TABLE manuals ADD COLUMN parent_id INTEGER")
            if "description" not in columns:
                self.db.execute("ALTER TABLE manuals ADD COLUMN description TEXT NOT NULL DEFAULT ''")

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def destroy(self) -> None:
        """The library is being removed; its directory, with this file in it, goes after this."""
        self.close()

    @contextmanager
    def writing(self) -> Iterator[None]:
        """A transaction."""
        with self._lock, self.db:
            yield

    def reading(self):
        return nullcontext()  # the connection is shared: a transaction here would be the writer's too

    # ---- writing

    def insert(self, manual: dict, pages: list[str]) -> int:
        names = [c for c in STORED if c in manual]
        manual_id = self.db.execute(
            f"INSERT INTO manuals ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
            [manual[c] for c in names]).lastrowid
        rows = [(manual_id, i, t) for i, t in enumerate(pages, start=1)]
        self.db.executemany("INSERT INTO pages (manual_id, page, text) VALUES (?, ?, ?)", rows)
        self.db.executemany("INSERT INTO pages_fts (manual_id, page, text) VALUES (?, ?, ?)", [r for r in rows if r[2]])
        self._index(manual_id)
        return manual_id

    def update(self, manual_id: int, values: dict) -> None:
        self.db.execute(f"UPDATE manuals SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
                        (*values.values(), manual_id))
        self._index(manual_id)

    def _index(self, manual_id: int) -> None:
        self.db.execute("DELETE FROM manuals_fts WHERE manual_id = ?", (manual_id,))
        self.db.execute(
            "INSERT INTO manuals_fts (title, brand, model, category, notes, manual_id)"
            " SELECT title, brand, model, category, notes, id FROM manuals WHERE id = ?", (manual_id,))
        # The description is searchable as page 0, which search shows as the first page.
        self.db.execute("DELETE FROM pages_fts WHERE manual_id = ? AND page = 0", (manual_id,))
        self.db.execute("INSERT INTO pages_fts (text, manual_id, page) SELECT description, id, 0 FROM manuals"
                        " WHERE id = ? AND description != ''", (manual_id,))

    def delete(self, manual_id: int) -> None:
        self.db.execute("DELETE FROM pages_fts WHERE manual_id = ?", (manual_id,))
        self.db.execute("DELETE FROM manuals_fts WHERE manual_id = ?", (manual_id,))
        self.db.execute("DELETE FROM manuals WHERE id = ?", (manual_id,))
        self.db.execute("UPDATE manuals SET parent_id = NULL WHERE parent_id = ?", (manual_id,))

    # ---- reading

    def _rows(self, sql: str, args: Sequence = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.db.execute(sql, args).fetchall()

    def _select(self, rest: str, args: tuple = ()) -> list[dict]:
        return [dict(r) for r in self._rows(f"SELECT {', '.join(COLUMNS)} FROM manuals {rest}", args)]

    def used(self) -> int:
        return self._rows("SELECT COALESCE(SUM(size), 0) FROM manuals")[0][0]

    def get(self, manual_id: int) -> dict | None:
        return next(iter(self._select("WHERE id = ?", (manual_id,))), None)

    def by_hash(self, sha256: str) -> dict | None:
        return next(iter(self._select("WHERE sha256 = ?", (sha256,))), None)

    def outline(self, manual_id: int) -> str:
        return self._rows("SELECT outline FROM manuals WHERE id = ?", (manual_id,))[0][0]

    def list(self, words: list[str], category: str) -> list[dict]:
        where, args = ["1 = 1"], []
        if words:
            where.append("id IN (SELECT manual_id FROM manuals_fts WHERE manuals_fts MATCH ?)")
            args.append(fts_query(words))
        if category:
            where.append("lower(category) = lower(?)")
            args.append(category)
        return self._select(f"WHERE {' AND '.join(where)} ORDER BY lower(category), lower(brand), lower(title)",
                            tuple(args))

    def extras(self, manual_id: int) -> list[dict]:
        return self._select("WHERE parent_id = ? ORDER BY added_at", (manual_id,))

    def categories(self) -> list[str]:
        return [r[0] for r in self._rows(
            "SELECT category FROM manuals WHERE category != '' GROUP BY category ORDER BY lower(category)")]

    def pages(self, manual_id: int, start: int, end: int) -> list[dict]:
        return [dict(r) for r in self._rows(
            "SELECT page, text FROM pages WHERE manual_id = ? AND page BETWEEN ? AND ? ORDER BY page",
            (manual_id, start, end))]

    def named(self, word: str) -> set[int]:
        """Manuals with this word in their title, brand, model, category or notes."""
        return {int(r[0]) for r in self._rows(
            "SELECT manual_id FROM manuals_fts WHERE manuals_fts MATCH ?", (fts_query([word]),))}

    def search(self, words: list[str], any_word: bool, manual_ids: list[int] | None, limit: int
               ) -> list[tuple[int, int, str]]:
        """(manual, page, snippet) of the best matching pages; page 0 is the manual's description."""
        sql = ("SELECT manual_id, page, snippet(pages_fts, 0, '[[', ']]', ' … ', ?) FROM pages_fts"
               " WHERE pages_fts MATCH ?")
        args: list = [SNIPPET_WORDS, fts_query(words, any_word)]
        if manual_ids is not None:
            sql += f" AND manual_id IN ({', '.join('?' * len(manual_ids))})"
            args += manual_ids
        return [(int(r[0]), int(r[1]), r[2])
                for r in self._rows(f"{sql} ORDER BY bm25(pages_fts) LIMIT ?", [*args, limit])]


# ---- Postgres ------------------------------------------------------------------------------------

class PostgresIndex:
    """One account's rows in the shared tables. The session is opened for the same account, so row-level
    security applies on top of the user_id in every query."""

    def __init__(self, session: Session, user_id: str):
        self.session = session
        self.user_id = user_id
        self._gone = threading.Event()

    def close(self) -> None:
        pass

    def destroy(self) -> None:
        with self.writing() as conn:
            self._gone.set()
            conn.execute("DELETE FROM manuals WHERE user_id = %s", (self.user_id,))

    @contextmanager
    def writing(self):
        """A transaction in which nobody else changes this library, also not another server process."""
        with self.session.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (self.user_id,))
            if self._gone.is_set():
                raise LookupError("This library was deleted.")
            yield conn

    def reading(self):
        return self.session.transaction()

    def _rows(self, sql: str, args: tuple = ()) -> list:
        with self.session.transaction() as conn:
            return conn.execute(sql, args).fetchall()

    # ---- writing

    def insert(self, manual: dict, pages: list[str]) -> int:
        """Add a manual under the next free number, or under manual["id"]."""
        with self.writing() as conn:
            manual_id = manual.get("id") or conn.execute(
                "SELECT COALESCE(MAX(id), 0) + 1 FROM manuals WHERE user_id = %s", (self.user_id,)).fetchone()[0]
            manual = {**manual, "id": manual_id, "user_id": self.user_id}
            names = [c for c in ("user_id", *STORED) if c in manual]
            conn.execute(f"INSERT INTO manuals ({', '.join(names)}) VALUES ({', '.join(['%s'] * len(names))})",
                         [manual[c] for c in names])
            self._insert_pages(conn, manual_id, enumerate(pages, start=1))
            self._index(conn, manual_id)
        return manual_id

    def _insert_pages(self, conn, manual_id: int, pages) -> None:
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO pages (user_id, manual_id, page, text, words)"
                            " VALUES (%s, %s, %s, %s, %s::tsvector)",
                            [(self.user_id, manual_id, page, text, ts_vector(text)) for page, text in pages])

    def update(self, manual_id: int, values: dict) -> None:
        with self.writing() as conn:
            conn.execute(f"UPDATE manuals SET {', '.join(f'{k} = %s' for k in values)} WHERE user_id = %s AND id = %s",
                         (*values.values(), self.user_id, manual_id))
            self._index(conn, manual_id)

    def _index(self, conn, manual_id: int) -> None:
        manual = self.get(manual_id)
        conn.execute("UPDATE manuals SET words = %s::tsvector WHERE user_id = %s AND id = %s",
                     (ts_vector(" ".join(manual[c] for c in META)), self.user_id, manual_id))
        # The description is searchable as page 0, which search shows as the first page.
        conn.execute("DELETE FROM pages WHERE user_id = %s AND manual_id = %s AND page = 0", (self.user_id, manual_id))
        if manual["description"]:
            self._insert_pages(conn, manual_id, [(0, manual["description"])])

    def delete(self, manual_id: int) -> None:
        with self.writing() as conn:
            conn.execute("DELETE FROM manuals WHERE user_id = %s AND id = %s", (self.user_id, manual_id))
            conn.execute("UPDATE manuals SET parent_id = NULL WHERE user_id = %s AND parent_id = %s",
                         (self.user_id, manual_id))

    # ---- reading

    def _select(self, rest: str, args: tuple = ()) -> list[dict]:
        return [dict(r) for r in self._rows(
            f"SELECT {', '.join(COLUMNS)} FROM manuals WHERE user_id = %s {rest}", (self.user_id, *args))]

    def used(self) -> int:
        return self._rows("SELECT COALESCE(SUM(size), 0)::bigint FROM manuals WHERE user_id = %s", (self.user_id,))[0][0]

    def get(self, manual_id: int) -> dict | None:
        return next(iter(self._select("AND id = %s", (manual_id,))), None)

    def by_hash(self, sha256: str) -> dict | None:
        return next(iter(self._select("AND sha256 = %s", (sha256,))), None)

    def outline(self, manual_id: int) -> str:
        return self._rows("SELECT outline FROM manuals WHERE user_id = %s AND id = %s", (self.user_id, manual_id))[0][0]

    def list(self, words: list[str], category: str) -> list[dict]:
        where, args = "", []
        if words:
            where += " AND words @@ %s::tsquery"
            args.append(ts_query(words))
        if category:
            where += " AND lower(category) = lower(%s)"
            args.append(category)
        order = ", ".join(f'lower({c}) COLLATE "C"' for c in ("category", "brand", "title"))
        return self._select(f"{where} ORDER BY {order}", tuple(args))

    def extras(self, manual_id: int) -> list[dict]:
        return self._select("AND parent_id = %s ORDER BY added_at", (manual_id,))

    def categories(self) -> list[str]:
        return [r[0] for r in self._rows(
            "SELECT category FROM manuals WHERE user_id = %s AND category <> '' GROUP BY category"
            ' ORDER BY lower(category) COLLATE "C"', (self.user_id,))]

    def pages(self, manual_id: int, start: int, end: int) -> list[dict]:
        return [dict(r) for r in self._rows(
            "SELECT page, text FROM pages WHERE user_id = %s AND manual_id = %s AND page BETWEEN %s AND %s"
            " ORDER BY page", (self.user_id, manual_id, max(1, start), end))]

    def named(self, word: str) -> set[int]:
        return {r[0] for r in self._rows("SELECT id FROM manuals WHERE user_id = %s AND words @@ %s::tsquery",
                                         (self.user_id, ts_query([word])))}

    def search(self, words: list[str], any_word: bool, manual_ids: list[int] | None, limit: int
               ) -> list[tuple[int, int, str]]:
        mine, args = "user_id = %s", [self.user_id]
        each = [ts_query([w]) for w in words]
        # Rare words count for more, as in FTS5's bm25; ts_rank alone does not know which words are rare.
        # words || '' unpacks a page's words once instead of once per searched word.
        total, *found = self._rows(
            "SELECT COUNT(*)" + ", COUNT(*) FILTER (WHERE words @@ %s::tsquery)" * len(each)
            + f" FROM (SELECT words || '' AS words FROM pages WHERE {mine} OFFSET 0) AS unpacked", (*each, *args))[0]
        weights = [max(1e-6, math.log((total - n + 0.5) / (n + 0.5))) for n in found]
        if manual_ids is not None:
            mine += " AND manual_id = ANY(%s)"
            args.append(manual_ids)
        score = " + ".join(["%s * ts_rank(words, %s::tsquery, 1)"] * len(each))
        rows = self._rows(
            f"SELECT manual_id, page, text FROM pages WHERE {mine} AND words @@ %s::tsquery"
            f" ORDER BY {score} DESC, manual_id, page LIMIT %s",
            (*args, ts_query(words, any_word), *(x for pair in zip(weights, each) for x in pair), limit))
        return [(r[0], r[1], snippet(r[2], words)) for r in rows]
