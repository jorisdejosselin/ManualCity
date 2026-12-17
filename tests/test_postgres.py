"""What only Postgres has: shared tables with row-level security, and the copy from SQLite."""

import threading

import psycopg
import pytest

from app.store import ManualError, Store
from tests.conftest import TEST_DATABASE_URL, postgres_store

ANN, BOB = "a" * 16, "b" * 16


def test_one_account_never_reaches_another(postgres, tmp_path, pdf):
    ann, bob = postgres_store(postgres, tmp_path, ANN), postgres_store(postgres, tmp_path, BOB)
    theirs = ann.add(pdf(["The child lock code"]), title="Oven", category="Kitchen", description="Secret note")
    same_number = bob.add(pdf(["The child lock code"]), title="Stove")  # the same PDF, the same number
    assert theirs["id"] == same_number["id"] == 1
    bob.update(1, title="Bob's stove")
    bob.delete(1)
    assert ann.get(1)["title"] == "Oven" and ann.search("child lock")
    assert bob.list() == bob.search("child") == bob.search("secret") == bob.categories() == []
    assert bob.used() == 0

    # Even SQL that forgets to say whose rows it wants
    with postgres.transaction(BOB) as conn:
        assert conn.execute("SELECT COUNT(*) FROM manuals").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0] == 0
        assert conn.execute("UPDATE manuals SET title = 'mine'").rowcount == 0
        assert conn.execute("DELETE FROM pages").rowcount == 0
    with postgres.transaction() as conn:  # nobody signed in
        assert conn.execute("SELECT COUNT(*) FROM manuals").fetchone()[0] == 0
    with postgres.pool.connection() as conn:  # nobody ever set, also after an earlier transaction did
        assert conn.execute("SELECT COUNT(*) FROM manuals").fetchone()[0] == 0
    for attempt in ("UPDATE manuals SET user_id = %s", "INSERT INTO pages VALUES (%s, 1, 9, 'x', '')"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with postgres.transaction(ANN) as conn:
                conn.execute(attempt, (BOB,))
    assert ann.get(1)["title"] == "Oven" and ann.pages(1, 1, 1)[0]["text"] == "The child lock code"


def test_shared_server_refuses_a_superuser(postgres_url):
    from app.db import Postgres
    with pytest.raises(SystemExit, match="superuser"):
        Postgres(TEST_DATABASE_URL, shared=True)


def test_destroy_removes_one_library_and_ends_it(postgres, tmp_path, pdf):
    ann, bob = postgres_store(postgres, tmp_path, ANN), postgres_store(postgres, tmp_path, BOB)
    ann.add(pdf(["One"]), title="One")
    bob.add(pdf(["Two"]), title="Two")
    ann.destroy()
    assert ann.list() == [] and len(bob.list()) == 1 and not ann.files.exists()
    with pytest.raises(LookupError):  # an upload that was still running does not bring rows back
        ann.add(pdf(["Late"]), title="Late")


def test_numbers_and_quota_hold_when_adding_at_once(postgres, tmp_path, pdf):
    """Two stores for one account, like two server processes."""
    data = [pdf([f"Manual number {i} text"]) for i in range(8)]
    stores = [postgres_store(postgres, tmp_path, ANN) for _ in range(2)]
    for s in stores:
        s.quota = sum(map(len, data[:5])) + 10
    full = []

    def add(i):
        try:
            stores[i % 2].add(data[i], title=f"M{i}")
        except ManualError as exc:
            full.append(str(exc))

    threads = [threading.Thread(target=add, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(m["id"] for m in stores[0].list()) == [1, 2, 3, 4, 5]
    assert len(full) == 3 and all("limit" in f for f in full)


def test_huge_page_and_nul(postgres, tmp_path):
    from app.index import ts_vector
    store = postgres_store(postgres, tmp_path, ANN)
    text = "first " + " ".join(f"word{i}é" for i in range(200_000)) + " x" * 20_000 + " y" * 3000
    assert len(ts_vector(text)) > 100_000
    store.index.insert({"title": "Big", "sha256": "0", "size": 1, "pages": 1, "text_pages": 1, "added_at": 1.0}, [text])
    assert store.search("first word17")[0]["page"] == 1
    assert store.update(1, title="N\x00UL \ud800")["title"]
    assert store.search("\x00") == [] and store.list(category="\x00") == []


def test_copy_from_sqlite(postgres_url, tmp_path, pdf):
    from app import migrate
    from app.accounts import Accounts, Identity
    from app.auth import OAuthProvider
    from app.db import Postgres, Session, SqliteDatabase
    db = SqliteDatabase(tmp_path / "auth.db")
    oauth, accounts = OAuthProvider(db, "", "http://localhost"), Accounts(db, 10)
    ann = accounts.sign_in("github", Identity("1", "ann@example.com", "Ann"))
    empty = accounts.sign_in("github", Identity("2", "", "No manuals"))
    session = oauth.new_session(ann)
    tokens = oauth._issue("client", ["read"], None, ann)
    old = Store(tmp_path / "users" / ann)
    Store(tmp_path / "users" / empty)
    Store(tmp_path / "users" / "gone").add(pdf(["Orphan"]), title="Orphan")
    for i in range(3):
        old.add(pdf([f"Cover {i}", "Error E15 means a leak"], outline=[("Errors", 2)]), title=f"M{i}", brand="Bosch")
    old.delete(2)
    old.update(3, parent_id=1, description="Gerätehöhe 850 mm")
    before = {"list": old.list(), "outline": old.outline(1), "pages": old.pages(1, 1, 9)}

    said = []
    counts = migrate.migrate(tmp_path, postgres_url, said.append)
    assert counts == {"users": 2, "oauth_clients": 0, "oauth_codes": 0, "oauth_tokens": 2, "web_sessions": 1,
                      "manuals": 2, "pages": 5}
    assert len(said) == 1 and "gone" in said[0]

    new_db = Postgres(postgres_url, shared=True)
    try:
        new = postgres_store(new_db, tmp_path / "users", ann)
        assert {"list": new.list(), "outline": new.outline(1), "pages": new.pages(1, 1, 9)} == before
        assert new.path(3).exists() and new.search("geratehohe")[0]["manual_id"] == 3
        assert [h["page"] for h in new.search("E15")] == [2, 2]
        new_auth = Session(new_db)
        new_oauth = OAuthProvider(new_auth, "", "http://localhost")
        assert new_oauth.session_user(session) == ann and new_oauth.access_token_user(tokens.access_token) == ann
        assert Accounts(new_auth, 10).get(ann)["email"] == "ann@example.com"
        with new_db.transaction() as conn:
            assert conn.execute("SELECT bool_and(relforcerowsecurity) FROM pg_class WHERE relname IN ('manuals', 'pages')"
                                ).fetchone()[0]
            assert conn.execute("SELECT COUNT(*) FROM manuals").fetchone()[0] == 0
        with pytest.raises(SystemExit, match="already has data"):
            migrate.migrate(tmp_path, postgres_url, said.append)
        assert len(new.list()) == 2
    finally:
        new_db.close()
    assert len(old.list()) == 2  # the SQLite side is untouched
