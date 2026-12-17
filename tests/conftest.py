import os
import secrets
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def make_pdf(pages: list[str], outline: list[tuple[str, int]] = ()) -> bytes:
    """A minimal valid PDF with one line of Helvetica text per page and an optional outline."""
    objs: list[bytes] = []
    n = len(pages)
    font_id = 3
    page_ids = [4 + 2 * i for i in range(n)]
    outline_root = 4 + 2 * n
    kids = " ".join(f"{p} 0 R" for p in page_ids)
    catalog = f"<< /Type /Catalog /Pages 2 0 R" + (f" /Outlines {outline_root} 0 R" if outline else "") + " >>"
    objs.append(catalog.encode())
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode())
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for i, text in enumerate(pages):
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET".encode()
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {page_ids[i] + 1} 0 R >>".encode())
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    if outline:
        first = outline_root + 1
        last = outline_root + len(outline)
        objs.append(f"<< /Type /Outlines /First {first} 0 R /Last {last} 0 R /Count {len(outline)} >>".encode())
        for j, (title, page) in enumerate(outline):
            oid = first + j
            links = (f" /Prev {oid - 1} 0 R" if j else "") + (f" /Next {oid + 1} 0 R" if oid < last else "")
            objs.append(f"<< /Title ({title}) /Parent {outline_root} 0 R /Dest [{page_ids[page - 1]} 0 R /Fit]{links} >>".encode())
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


@pytest.fixture
def pdf():
    return make_pdf


TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
ROLE = "manualcity_test"


@pytest.fixture
def postgres_url():
    """An empty Postgres database, owned by an ordinary role. TEST_DATABASE_URL is a superuser's."""
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set")
    import psycopg
    from psycopg.conninfo import make_conninfo
    name = f"manualcity_test_{secrets.token_hex(4)}"
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as admin:
        if not admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (ROLE,)).fetchone():
            admin.execute(f"CREATE ROLE {ROLE} LOGIN PASSWORD '{ROLE}'")
        admin.execute(f"CREATE DATABASE {name} OWNER {ROLE}")
    yield make_conninfo(TEST_DATABASE_URL, dbname=name, user=ROLE, password=ROLE)
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as admin:
        admin.execute(f"DROP DATABASE {name} WITH (FORCE)")


@pytest.fixture(params=["sqlite", "postgres"])
def database_url(request, monkeypatch):
    """Runs a test on both databases: "" for SQLite, otherwise a Postgres URL, also in DATABASE_URL."""
    url = request.getfixturevalue("postgres_url") if request.param == "postgres" else ""
    monkeypatch.setenv("DATABASE_URL", url)
    return url


@pytest.fixture
def postgres(postgres_url):
    from app.db import Postgres
    db = Postgres(postgres_url, shared=True)
    yield db
    db.close()


@pytest.fixture
def auth_db(database_url, tmp_path):
    from app.db import Postgres, Session, SqliteDatabase
    if not database_url:
        yield SqliteDatabase(tmp_path / "auth.db")
        return
    db = Postgres(database_url)
    yield Session(db)
    db.close()


def postgres_store(db, folder, user_id):
    from app.db import Session
    from app.index import PostgresIndex
    from app.store import Store
    return Store(folder / user_id, index=PostgresIndex(Session(db, user_id), user_id))


@pytest.fixture
def store(database_url, tmp_path):
    from app.db import Postgres
    from app.store import Store
    if not database_url:
        yield Store(tmp_path)
        return
    db = Postgres(database_url)
    yield postgres_store(db, tmp_path, "owner")
    db.close()


@pytest.fixture
def client(database_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("MANUALS_PASSWORD", raising=False)
    yield from _client()


@pytest.fixture
def auth_client(database_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MANUALS_PASSWORD", "correct horse")
    monkeypatch.setenv("PUBLIC_URL", "http://localhost:8080")
    for name in ("WEB_AUTH", "API_TOKEN", "PUBLIC_ROUTE_HEADER"):
        monkeypatch.delenv(name, raising=False)
    yield from _client()


@pytest.fixture
def split_client(database_url, tmp_path, monkeypatch):
    """Password for MCP, web UI left to the network (WEB_AUTH=off) behind a split-routing proxy."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MANUALS_PASSWORD", "correct horse")
    monkeypatch.setenv("PUBLIC_URL", "http://localhost:8080")
    monkeypatch.setenv("WEB_AUTH", "off")
    monkeypatch.delenv("API_TOKEN", raising=False)
    yield from _client()


@pytest.fixture
def token_client(database_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MANUALS_PASSWORD", "correct horse")
    monkeypatch.setenv("PUBLIC_URL", "http://localhost:8080")
    monkeypatch.setenv("API_TOKEN", "s3cret-token")
    monkeypatch.delenv("WEB_AUTH", raising=False)
    yield from _client()


def _client():
    import importlib
    import app.main as main
    main = importlib.reload(main)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        yield c


@pytest.fixture
def accounts_app(database_url, tmp_path, monkeypatch):
    """ACCOUNTS=on with GitHub sign-in; the identity GitHub returns is whatever the test puts in who["id"]."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ACCOUNTS", "on")
    monkeypatch.setenv("PUBLIC_URL", "http://localhost:8080")
    monkeypatch.setenv("GITHUB_CLIENT_ID", "gh-id")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "gh-secret")
    monkeypatch.setenv("QUOTA_MB", "1")
    monkeypatch.setenv("MIN_FREE_MB", "0")
    for name in ("MANUALS_PASSWORD", "WEB_AUTH", "API_TOKEN", "GOOGLE_CLIENT_ID", "MAX_SIGNUPS_PER_DAY"):
        monkeypatch.delenv(name, raising=False)
    import importlib
    import app.accounts as accounts
    import app.main as main
    who = {"id": "1"}

    async def fake_identity(provider, code, verifier, redirect_uri):
        assert code == "the-code" and verifier and redirect_uri.endswith("/auth/github/callback")
        return accounts.Identity(who["id"], f"user{who['id']}@example.com", f"User {who['id']}")

    monkeypatch.setattr(accounts, "fetch_identity", fake_identity)
    main = importlib.reload(main)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        yield c, who, main
