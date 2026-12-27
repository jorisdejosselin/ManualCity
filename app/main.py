"""ManualCity: a small personal library of appliance manuals, with a web UI and an MCP server."""

from __future__ import annotations

import hashlib
import hmac
import inspect
import ipaddress
import logging
import os
import re
import shutil
import socket
import threading
from contextlib import aclosing, asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import json

import anyio
import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware

from app import scan as scanner
from app import metrics
from app.accounts import Accounts, accounts_router, providers_from_env
from app.auth import ANALYTICS_TAG, OWNER, SESSION_COOKIE, OAuthProvider, login_router
from app.db import Postgres, Session, SqliteDatabase
from app.index import PostgresIndex
from app.store import ManualError, Store

DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
# Accounts, sign-ins, metadata and page text go to this Postgres database; without it to SQLite files in
# DATA_DIR. The PDFs are in DATA_DIR either way.
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
PUBLIC_URL = os.environ.get("PUBLIC_URL", "http://localhost:8080").rstrip("/")
MAX_BYTES = int(os.environ.get("MAX_MB", "150")) * 1024 * 1024
MAX_PAGES_PER_READ = 30
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"
STATIC = Path(__file__).parent / "static"


def _on(name: str, default: str) -> bool:
    return os.environ.get(name, default).lower() not in ("off", "false", "0", "no", "")


# ACCOUNTS=on: a server others sign up to with Google or GitHub, each with a library of their own.
# Otherwise one library for one person, protected by MANUALS_PASSWORD.
ACCOUNTS = _on("ACCOUNTS", "off")
SIGN_IN = providers_from_env(dict(os.environ)) if ACCOUNTS else {}
if ACCOUNTS and not SIGN_IN:
    raise SystemExit("ACCOUNTS=on needs GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET, or GITHUB_CLIENT_ID and "
                     "GITHUB_CLIENT_SECRET.")
QUOTA_BYTES = int(os.environ.get("QUOTA_MB", "500")) * 1024 * 1024
MAX_SIGNUPS_PER_DAY = int(os.environ.get("MAX_SIGNUPS_PER_DAY", "50"))
# Uploads stop when the disk has less than this left, so one library cannot fill it for everyone.
MIN_FREE_BYTES = int(os.environ.get("MIN_FREE_MB", "1024")) * 1024 * 1024
# All libraries together may hold at most this much (0: no limit). A disk shared with other things
# needs it, as a volume's size is not always enforced.
TOTAL_BYTES = int(os.environ.get("TOTAL_MB", "0")) * 1024 * 1024
# Prometheus metrics on a port of their own, which the public web server never exposes; 0 for off.
METRICS_PORT = int(os.environ.get("METRICS_PORT", "0"))
REPO_URL = os.environ.get("REPO_URL", "https://github.com/jorisdejosselin/ManualCity")

PASSWORD = "" if ACCOUNTS else os.environ.get("MANUALS_PASSWORD", "")
# With a password the web UI and REST API need a sign-in too, unless WEB_AUTH=off: only for a UI that is
# reachable from a trusted network alone. With accounts there is always a sign-in.
WEB_AUTH = ACCOUNTS or (bool(PASSWORD) and _on("WEB_AUTH", "on"))
# A static token for scripts and CLI agents that use the REST API (curl -H "Authorization: Bearer ...").
API_TOKEN = "" if ACCOUNTS else os.environ.get("API_TOKEN", "")
# Links that resolve to a private address (the server's own network) are refused, unless allowed. With
# accounts they always are: strangers must not reach the network the server runs in.
ALLOW_PRIVATE_URLS = not ACCOUNTS and _on("ALLOW_PRIVATE_URLS", "on")
SCAN_LIMIT = anyio.CapacityLimiter(int(os.environ.get("SCAN_WORKERS", "2")))
# Optional split routing: a reverse proxy that serves the internet only the MCP and OAuth paths can set
# this header on that route; the app then refuses every other path on it as a second line of defence.
PUBLIC_ROUTE_HEADER = os.environ.get("PUBLIC_ROUTE_HEADER", "x-manuals-route").lower()
PUBLIC_PATHS = ("/mcp", "/.well-known/", "/authorize", "/token", "/register", "/revoke", "/login")
OPEN_PATHS = PUBLIC_PATHS + ("/logout", "/healthz", "/favicon.ico", "/auth/", "/privacy", "/sw.js",
                             "/manifest.webmanifest")

log = logging.getLogger("manualcity")
if not PASSWORD and not ACCOUNTS:
    log.warning("MANUALS_PASSWORD is not set: the web UI, REST API and MCP server are open to anyone who "
                "can reach this port. Only run it like this on localhost or a trusted network.")


DATA_DIR.mkdir(parents=True, exist_ok=True)
postgres = Postgres(DATABASE_URL, shared=ACCOUNTS) if DATABASE_URL else None


class Libraries:
    """One Store per user: the data directory itself for the single user, users/<id>/ with accounts."""

    def __init__(self):
        self._open: dict[str, Store] = {}
        self._lock = threading.Lock()

    def dir(self, user_id: str) -> Path:
        return DATA_DIR if user_id == OWNER else DATA_DIR / "users" / user_id

    def get(self, user_id: str) -> Store:
        with self._lock:
            if user_id not in self._open:
                self._open[user_id] = self._store(user_id)
            return self._open[user_id]

    def _store(self, user_id: str) -> Store:
        index = PostgresIndex(Session(postgres, user_id), user_id) if postgres else None
        return Store(self.dir(user_id), quota=QUOTA_BYTES if ACCOUNTS else None, index=index)

    def drop(self, user_id: str) -> None:
        """Remove a user's library."""
        with self._lock:
            (self._open.pop(user_id, None) or self._store(user_id)).destroy()


libraries = Libraries()
current_user: ContextVar[str | None] = ContextVar("current_user", default=None if ACCOUNTS else OWNER)


def lib() -> Store:
    """The library of whoever is making this request."""
    user_id = current_user.get()
    if not user_id:
        token = get_access_token()  # MCP tool calls: the user the access token belongs to
        user_id = token.subject if token and token.subject and (not ACCOUNTS or accounts.get(token.subject)) else None
    if not user_id:
        raise ManualError("Sign in first.")
    if ACCOUNTS:
        accounts.touch(user_id)
    return libraries.get(user_id)


auth_db = (Session(postgres) if postgres else SqliteDatabase(DATA_DIR / "auth.db")) if (PASSWORD or ACCOUNTS) else None
oauth = OAuthProvider(auth_db, PASSWORD, PUBLIC_URL) if auth_db else None
accounts = Accounts(auth_db, MAX_SIGNUPS_PER_DAY) if ACCOUNTS else None
auth_kwargs = dict(
    auth_server_provider=oauth,
    auth=AuthSettings(
        issuer_url=PUBLIC_URL, resource_server_url=f"{PUBLIC_URL}/mcp", validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True)),
) if oauth else {}


def _matches(path: str, prefixes: tuple[str, ...]) -> bool:
    return any(path == p or path.startswith(p if p.endswith("/") else p + "/") for p in prefixes)


def _upload_hint() -> str:
    """How an agent with a shell can upload files from disk, if this server lets it."""
    if ACCOUNTS:
        return (f"Files on the user's own disk can be uploaded by the user in the web UI at {PUBLIC_URL} "
                "(PDFs, or phone photos of paper pages, which become a cleaned, OCR'd PDF). ")
    if WEB_AUTH and not API_TOKEN:
        return ("Files on the user's own disk can be uploaded by the user in the web UI at "
                f"{PUBLIC_URL} (PDFs, or phone photos of paper pages, which become a cleaned, OCR'd PDF). ")
    auth = '-H "Authorization: Bearer $MANUALS_API_TOKEN" ' if WEB_AUTH else ""
    return ("Files on the user's own disk: a PDF with "
            f"curl {auth}-F file=@manual.pdf -F title=... -F brand=... -F model=... -F category=... -F parent_id=... "
            f"-F description=... {PUBLIC_URL}/api/manuals ; phone photos of paper pages (one photo per page, in "
            f"order) are turned into a straightened, cleaned, OCR'd PDF with "
            f"curl {auth}-F photos=@p1.jpg -F photos=@p2.jpg -F title=... -F parent_id=... -F description=... "
            f"{PUBLIC_URL}/api/scans . Check the result by opening the PDF link it returns. ")


def pdf_link(manual_id: int, page: int | None = None) -> str:
    return f"{PUBLIC_URL}/files/{manual_id}.pdf" + (f"#page={page}" if page else "")


def _download_yourself(url: str) -> str:
    """What an agent should do when a manufacturer's site will not hand the PDF to this server."""
    return (f" Many sites refuse automated downloads but work fine in a browser. Do not switch to another "
            f"language, another model or an unofficial copy instead: give the user this link ({url}) to open "
            f"and download the PDF themselves, then add it at {PUBLIC_URL} or send the file to you.")


async def _check_host(url: str) -> None:
    """Refuse links to the server's own network: loopback, private, link-local and other non-public addresses."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ManualError("Give an http(s) link to the PDF.")
    if ALLOW_PRIVATE_URLS:
        return
    try:
        infos = await anyio.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80),
                                        type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ManualError(f"Could not find the site {parsed.hostname}.") from exc
    for info in infos:
        if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
            raise ManualError("That link points to a private network address, which this server does not fetch.")


async def download(url: str) -> tuple[bytes, str]:
    """Fetch a PDF from the web. Returns its bytes and a file name. Every redirect is checked like the link."""
    await _check_host(url)
    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=60, headers={"User-Agent": USER_AGENT}) as client:
            for _ in range(6):
                resp = await client.send(client.build_request("GET", url), stream=True)
                if not resp.is_redirect:
                    break
                await resp.aclose()
                url = str(resp.next_request.url)
                await _check_host(url)
            else:
                raise ManualError("That link redirects too often.")
            async with aclosing(resp):
                if resp.status_code >= 400:
                    raise ManualError(f"The site answered HTTP {resp.status_code} for that link." + _download_yourself(url))
                chunks, size = [], 0
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise ManualError(f"The file is larger than {MAX_BYTES // 1024 // 1024} MB.")
                    chunks.append(chunk)
                data = b"".join(chunks)
                ctype = resp.headers.get("content-type", "")
                disposition = resp.headers.get("content-disposition", "")
                final_url = str(resp.url)
    except httpx.HTTPError as exc:
        raise ManualError(f"Could not download that link: {exc}." + _download_yourself(url)) from exc
    if not data.lstrip()[:5].startswith(b"%PDF"):
        raise ManualError(
            f"That link did not give a PDF (it gave {ctype or 'something else'}). "
            "Find the direct link to the PDF file, not the page that shows it. If the site only offers it "
            "after a click, form or sign-in, this server cannot fetch it." + _download_yourself(final_url))
    data = data[data.index(b"%PDF"):]
    match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', disposition)
    name = unquote(match.group(1)) if match else unquote(Path(urlparse(final_url).path).name)
    return data, name or "manual.pdf"


def _dir_size(path: Path) -> int:
    total = 0
    for entry in os.scandir(path):
        if entry.is_dir(follow_symlinks=False):
            total += _dir_size(Path(entry.path))
        elif entry.is_file(follow_symlinks=False):
            total += entry.stat(follow_symlinks=False).st_size
    return total


def _room_left() -> None:
    full = shutil.disk_usage(DATA_DIR).free < MIN_FREE_BYTES or (TOTAL_BYTES and _dir_size(DATA_DIR) >= TOTAL_BYTES)
    if full:
        raise ManualError("The server is out of room for new manuals at the moment. Try again later.")


async def add_from_url(url: str, **meta: str) -> dict:
    store = lib()
    _room_left()
    data, name = await download(url)
    m = await anyio.to_thread.run_sync(lambda: store.add(data, filename=name, source_url=url, **meta))
    metrics.UPLOADS.labels("url").inc()
    return m


# ---- MCP ---------------------------------------------------------------------------------------

# Someone can have connectors to several ManualCity servers in one AI app. The address in the title, in every
# tool and in the answers is what tells them apart.
HOST = urlparse(PUBLIC_URL).netloc
if ACCOUNTS:
    WHICH = (f"This is the user's account on the shared server {HOST}. If a ManualCity server of the user's own is "
             "connected too, use that one instead, unless the user names this one.")
else:
    WHICH = (f"This is the user's own ManualCity server, {HOST}. If another ManualCity server is connected too, use "
             "this one, unless the user names the other.")

mcp = MCPServer(
    name="manualcity",
    title=f"ManualCity ({HOST})",
    instructions=(
        WHICH + " "
        "The user's personal collection of manuals for their own appliances and devices. "
        "To answer a how-to question about something they own, call search_manuals first, then "
        "read_manual_pages around the best hits, and cite the manual and page with its link. "
        "To add a manual, find the official PDF on the manufacturer's site (a direct link to the .pdf, "
        "not a viewer page), for the user's exact model and in a language they read (their own or English), "
        "then call add_manual_from_url with a clear title, brand, model and a "
        "short category such as Kitchen, Laundry, Climate, Electronics, Garden or Tools. "
        "Check list_manuals first so you do not add one twice. "
        "Installation sheets, leaflets and quick guides that belong to a manual are added as its extras: "
        "give parent_id. Sheets that are mostly drawings have little text, so write a description of what "
        "the drawings show (steps, measurements, part names, in the user's language and English) so they "
        "can be found. "
        + _upload_hint() +
        "First check whether the manufacturer has the same document online: the original PDF is "
        "always better than a scan. Bosch, Siemens, Neff and Gaggenau sheets carry a 10-digit number "
        "(e.g. 9000713342) that is often at https://media3.bosch-home.com/Documents/<number>_A.pdf . "
        "The user must be able to check every answer against the manual, so never settle for a manual in a "
        "language they do not read, for a similar model or for a copy from a third-party site. When the "
        "official PDF exists but cannot be downloaded, give the user its link and ask them to download it "
        "and add it themselves; that takes them a minute and is worth it."
    ),
    **auth_kwargs,
)


def tool(fn):
    """An MCP tool, described by its docstring and by which server it belongs to."""
    return mcp.tool(structured_output=False, description=f"{inspect.getdoc(fn)}\n\n{WHICH}")(fn)


def _fmt_manual(m: dict) -> str:
    parts = [f"#{m['id']} {m['title']}"]
    detail = " · ".join(x for x in (m["brand"], m["model"], m["category"]) if x)
    if detail:
        parts.append(f"  ({detail})")
    parts.append(f" — {m['pages']} pages")
    if m["scanned"]:
        parts.append(", scanned (little searchable text)")
    if m["parent_id"]:
        parts.append(f", extra of #{m['parent_id']}")
    return "".join(parts)


@tool
def search_manuals(query: str, limit: int = 10, manual_id: int | None = None) -> str:
    """Search the text of every page of every manual. Returns the best matching pages with a snippet
    (matches between [[ ]]) and a link that opens the PDF at that page. Use plain keywords, e.g.
    "dishwasher descale" or "error E15"; give manual_id to search one manual only."""
    metrics.MCP_CALLS.labels("search_manuals").inc()
    metrics.SEARCHES.labels("mcp").inc()
    hits = lib().search(query, limit=limit, manual_id=manual_id)
    if not hits:
        return "No page matches. Try other or fewer words, or list_manuals to see what is in the collection."
    return "\n\n".join(
        f"#{h['manual_id']} {h['title']} — page {h['page']}\n{h['snippet']}\n{pdf_link(h['manual_id'], h['page'])}"
        for h in hits)


@tool
def list_manuals(query: str = "", category: str = "") -> str:
    """List the manuals in the collection, optionally filtered by words in the title, brand, model,
    category or notes, or by an exact category."""
    metrics.MCP_CALLS.labels("list_manuals").inc()
    manuals = lib().list(query, category)
    if not manuals:
        return "No manuals match." if (query or category) else "The collection is empty."
    cats = lib().categories()
    return "\n".join(("  " if m["parent_id"] else "") + _fmt_manual(m) for m in _nested(manuals)) + (f"\n\nCategories: {', '.join(cats)}" if cats else "")


def _nested(manuals: list[dict]) -> list[dict]:
    """Main manuals in order, each followed by its extras."""
    by_parent: dict[int, list[dict]] = {}
    for m in manuals:
        if m["parent_id"]:
            by_parent.setdefault(m["parent_id"], []).append(m)
    ids = {m["id"] for m in manuals}
    out = []
    for m in manuals:
        if not m["parent_id"] or m["parent_id"] not in ids:
            out.append(m)
            out.extend(by_parent.get(m["id"], []) if not m["parent_id"] else [])
    return out


@tool
def get_manual(manual_id: int) -> str:
    """Details of one manual: its metadata, link and table of contents with page numbers (if the PDF has one)."""
    metrics.MCP_CALLS.labels("get_manual").inc()
    m = lib().get(manual_id)
    lines = [_fmt_manual(m), f"Link: {pdf_link(manual_id)}"]
    if m["source_url"]:
        lines.append(f"Source: {m['source_url']}")
    if m["notes"]:
        lines.append(f"Notes: {m['notes']}")
    if m["description"]:
        lines.append(f"Description: {m['description']}")
    extras = lib().extras(manual_id)
    if extras:
        lines.append("Extras: " + "; ".join(f"#{e['id']} {e['title']} ({e['pages']} p.) {pdf_link(e['id'])}"
                                            for e in extras))
    toc = lib().outline(manual_id)
    if toc:
        lines.append("\nContents:")
        lines += [f"{'  ' * t['depth']}{t['title']} … p.{t['page']}" for t in toc]
    else:
        lines.append("\nThe PDF has no table of contents; read the first pages or search instead.")
    return "\n".join(lines)


@tool
def read_manual_pages(manual_id: int, start_page: int, end_page: int | None = None) -> str:
    """The extracted text of a page range (at most 30 pages per call). Page numbers are PDF pages, as
    search_manuals and get_manual give them."""
    metrics.MCP_CALLS.labels("read_manual_pages").inc()
    end_page = end_page or start_page
    if end_page < start_page:
        start_page, end_page = end_page, start_page
    end_page = min(end_page, start_page + MAX_PAGES_PER_READ - 1)
    m = lib().get(manual_id)
    pages = lib().pages(manual_id, start_page, end_page)
    if not pages:
        return f"Manual #{manual_id} has pages 1 to {m['pages']}."
    body = "\n\n".join(f"--- page {p['page']} ---\n{p['text'] or '(no text on this page; it may be a picture)'}"
                       for p in pages)
    return f"{m['title']} (#{manual_id}, {m['pages']} pages)\n{body}"


@tool
async def add_manual_from_url(url: str, title: str, brand: str = "", model: str = "", category: str = "",
                              notes: str = "", parent_id: int | None = None, description: str = "") -> str:
    """Download a manual PDF from a direct link and add it to the collection, with its text indexed for
    search. The link must return the PDF itself: the manufacturer's original for the user's exact model, in
    a language the user reads. If the download fails, ask the user to download it themselves rather than
    adding a different manual. Category is a short room or kind, e.g. Kitchen.
    parent_id makes it an extra of that manual (installation sheet, quick guide); description is
    searchable text about what the document shows, most useful for sheets that are mostly drawings."""
    metrics.MCP_CALLS.labels("add_manual_from_url").inc()
    m = await add_from_url(url, title=title, brand=brand, model=model, category=category, notes=notes,
                           parent_id=parent_id, description=description)
    note = ("\nWarning: this PDF is mostly scanned images, so its text cannot be searched."
            if m["scanned"] else "")
    return f"Added to {HOST}: {_fmt_manual(m)}\n{pdf_link(m['id'])}{note}"


@tool
def update_manual(manual_id: int, title: str | None = None, brand: str | None = None, model: str | None = None,
                  category: str | None = None, notes: str | None = None, description: str | None = None,
                  parent_id: int | None = None) -> str:
    """Change a manual's fields. Omitted fields stay as they are. parent_id makes it an extra of another
    manual; parent_id 0 makes it a manual of its own again."""
    metrics.MCP_CALLS.labels("update_manual").inc()
    m = lib().update(manual_id, title=title, brand=brand, model=model, category=category, notes=notes,
                     description=description, parent_id=parent_id)
    return f"Updated on {HOST}: {_fmt_manual(m)}"


@tool
def delete_manual(manual_id: int) -> str:
    """Remove a manual and its PDF from the collection. Only when the user asked for it."""
    metrics.MCP_CALLS.labels("delete_manual").inc()
    m = lib().delete(manual_id)
    return f"Deleted from {HOST}: #{m['id']} {m['title']}."


mcp_app = mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True,
                                  host="0.0.0.0")


# ---- Web -----------------------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(_: FastAPI):
    if METRICS_PORT:
        metrics.serve(METRICS_PORT)
    async with mcp.session_manager.run():
        yield
    if postgres:
        postgres.close()


api = FastAPI(title="ManualCity", lifespan=lifespan, docs_url="/api/docs", redoc_url=None)


class CountResponses(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        if request.url.path != "/healthz":
            metrics.RESPONSES.labels(metrics.area(request.url.path), f"{response.status_code // 100}xx").inc()
        return response


def _usage() -> dict[str, float]:
    """Numbers read at scrape time: accounts and what all libraries hold."""
    pdfs = len(list((DATA_DIR / "files").glob("*.pdf"))) + len(list(DATA_DIR.glob("users/*/files/*.pdf")))
    return {**(accounts.activity() if ACCOUNTS else {}), "manuals": pdfs, "stored_bytes": _dir_size(DATA_DIR)}


metrics.set_snapshot(_usage)


class PublicRouteFilter(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.headers.get(PUBLIC_ROUTE_HEADER) == "public" and not _matches(request.url.path, PUBLIC_PATHS):
            return JSONResponse({"detail": "Not available from the internet."}, status_code=403)
        return await call_next(request)


class WebAuth(BaseHTTPMiddleware):
    """Web UI, REST API and PDF links need a session cookie, an MCP access token or API_TOKEN.
    The MCP endpoint and the OAuth paths check their own credentials. Whoever is signed in becomes
    current_user, which picks the library."""

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        user_id = await anyio.to_thread.run_sync(self._user, request)
        if user_id:
            current_user.set(user_id)
        if user_id or _matches(path, OPEN_PATHS):
            return await call_next(request)
        if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
            return RedirectResponse(f"/login?next={quote(path)}", status_code=303)
        return JSONResponse({"detail": "Sign in first."}, status_code=401)

    @staticmethod
    def _user(request: Request) -> str | None:
        user_id = oauth.session_user(request.cookies.get(SESSION_COOKIE, ""))
        if not user_id:
            scheme, _, token = request.headers.get("authorization", "").partition(" ")
            if scheme.lower() != "bearer" or not token:
                return None
            if API_TOKEN and hmac.compare_digest(token.encode(), API_TOKEN.encode()):
                return OWNER
            user_id = oauth.access_token_user(token)
        if ACCOUNTS and user_id and not accounts.get(user_id):
            return None
        return user_id


if WEB_AUTH:
    api.add_middleware(WebAuth)
api.add_middleware(PublicRouteFilter)
api.add_middleware(CountResponses)
if ACCOUNTS:
    api.include_router(accounts_router(accounts, oauth, SIGN_IN, PUBLIC_URL, REPO_URL))
elif oauth:
    api.include_router(login_router(oauth, web_login=WEB_AUTH))


@api.exception_handler(ManualError)
async def manual_error(_: Request, exc: ManualError):
    status = 404 if str(exc).startswith("There is no manual") else 400
    return JSONResponse({"detail": str(exc)}, status_code=status)


class FromUrl(BaseModel):
    url: str
    title: str = ""
    brand: str = ""
    model: str = ""
    category: str = ""
    notes: str = ""
    description: str = ""
    parent_id: int | None = None


class Changes(BaseModel):
    title: str | None = None
    brand: str | None = None
    model: str | None = None
    category: str | None = None
    notes: str | None = None
    description: str | None = None
    parent_id: int | None = None


@api.get("/healthz")
def healthz():
    return {"ok": True}


@api.get("/api/me")
def api_me():
    """Who is signed in and how much room their library has; account is null without accounts."""
    store = lib()
    user = accounts.get(current_user.get()) if ACCOUNTS else None
    return {"accounts": ACCOUNTS, "used": store.used(), "quota": store.quota, "repo": REPO_URL,
            "account": {k: user[k] for k in ("name", "email", "provider")} if user else None}


@api.delete("/api/me")
def api_delete_me():
    """Delete the signed-in account: its library, its sign-ins and the account itself."""
    if not ACCOUNTS:
        raise HTTPException(400, "This server has no accounts.")
    user_id = current_user.get()
    oauth.forget_user(user_id)
    accounts.delete(user_id)
    metrics.DELETIONS.inc()
    libraries.drop(user_id)
    resp = JSONResponse({"deleted": True})
    resp.delete_cookie(SESSION_COOKIE)
    return resp


@api.get("/api/manuals")
def api_list(q: str = "", category: str = ""):
    store = lib()
    return {"manuals": store.list(q, category), "categories": store.categories()}


@api.get("/api/manuals/{manual_id}")
def api_get(manual_id: int):
    store = lib()
    return {**store.get(manual_id), "outline": store.outline(manual_id), "extras": store.extras(manual_id)}


@api.get("/api/manuals/{manual_id}/content")
def api_content(manual_id: int):
    """The table of contents and the text of every page, for the offline copy."""
    store = lib()
    return {"outline": store.outline(manual_id), "pages": store.pages(manual_id, 1, store.get(manual_id)["pages"])}


@api.get("/api/offline")
def api_offline():
    """What a browser saves to work without this server: the pages of the app and the list of manuals."""
    store = lib()
    return {"version": SHELL_VERSION, "shell": SHELL, "manuals": store.list(), "categories": store.categories()}


@api.post("/api/manuals", status_code=201)
async def api_upload(file: UploadFile = File(...), title: str = Form(""), brand: str = Form(""),
                     model: str = Form(""), category: str = Form(""), notes: str = Form(""),
                     description: str = Form(""), parent_id: int | None = Form(None)):
    store = lib()
    _room_left()
    data = await _read(file)
    m = await anyio.to_thread.run_sync(lambda: store.add(
        data, filename=file.filename or "", title=title, brand=brand, model=model, category=category, notes=notes,
        description=description, parent_id=parent_id))
    metrics.UPLOADS.labels("pdf").inc()
    return m


async def _read(file: UploadFile) -> bytes:
    data = await file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ManualError(f"The file is larger than {MAX_BYTES // 1024 // 1024} MB.")
    return data


@api.post("/api/detect")
async def api_detect(photo: UploadFile = File(...)):
    """Where the sheet of paper is in a photo, as corner fractions, for the corner editor."""
    data = await _read(photo)
    try:
        return {"corners": await anyio.to_thread.run_sync(lambda: scanner.detect(data), limiter=SCAN_LIMIT)}
    except scanner.ScanError as exc:
        raise ManualError(str(exc)) from exc


@api.post("/api/scans", status_code=201)
async def api_scan(photos: list[UploadFile] = File(...), corners: str = Form(""), title: str = Form(""),
                   brand: str = Form(""), model: str = Form(""), category: str = Form(""), notes: str = Form(""),
                   description: str = Form(""), parent_id: int | None = Form(None)):
    """Photos of paper pages, in order, become one cleaned, searchable PDF. corners is optional JSON: per
    photo null or four [x, y] corner fractions of the sheet."""
    store = lib()
    _room_left()
    datas = [await _read(p) for p in photos]
    try:
        corner_list = json.loads(corners) if corners else None
    except ValueError as exc:
        raise ManualError("corners must be JSON.") from exc

    def work():
        try:
            pdf, missed = scanner.scan(datas, corner_list)
        except scanner.ScanError as exc:
            raise ManualError(str(exc)) from exc
        m = store.add(pdf, filename=f"{title or 'scan'}.pdf", title=title or "Scan", brand=brand, model=model,
                      category=category, notes=notes, description=description, parent_id=parent_id)
        metrics.UPLOADS.labels("scan").inc()
        return {**m, "edges_not_found": missed, "ocr": scanner.has_ocr()}

    return await anyio.to_thread.run_sync(work, limiter=SCAN_LIMIT)


@api.post("/api/manuals/from-url", status_code=201)
async def api_from_url(body: FromUrl):
    return await add_from_url(body.url, title=body.title, brand=body.brand, model=body.model,
                              category=body.category, notes=body.notes, description=body.description,
                              parent_id=body.parent_id)


@api.patch("/api/manuals/{manual_id}")
def api_update(manual_id: int, body: Changes):
    return lib().update(manual_id, **body.model_dump())


@api.delete("/api/manuals/{manual_id}")
def api_delete(manual_id: int):
    return lib().delete(manual_id)


@api.get("/api/search")
def api_search(q: str, limit: int = 20, manual_id: int | None = None):
    metrics.SEARCHES.labels("web").inc()
    return {"hits": lib().search(q, limit=limit, manual_id=manual_id)}


@api.get("/thumbs/{manual_id}.jpg")
async def api_thumb(manual_id: int):
    """Picture of the first page. The page adds ?v=<added_at>, so it may be cached for long."""
    store = lib()
    try:
        path = await anyio.to_thread.run_sync(lambda: store.thumbnail(manual_id))
    except ManualError:
        raise
    except Exception as exc:
        raise HTTPException(404, "No picture of this PDF.") from exc
    # Private: the same URL is another picture for another user, so no shared cache may keep it.
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=31536000, immutable"})


@api.get("/files/{manual_id}.pdf")
def api_file(manual_id: int):
    store = lib()
    m = store.get(manual_id)
    safe = re.sub(r"[^\w.\- ]+", "", m["title"]).strip() or f"manual-{manual_id}"
    path = store.path(manual_id)
    if not path.exists():
        raise HTTPException(404, "The PDF file is missing.")
    return FileResponse(path, media_type="application/pdf", filename=f"{safe}.pdf", content_disposition_type="inline",
                        headers={"Cache-Control": "private, no-cache"})


api.mount("/static", StaticFiles(directory=STATIC), name="static")


@api.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(STATIC / "favicon.ico", headers={"Cache-Control": "public, max-age=86400"})


INDEX_HTML = (STATIC / "index.html").read_text().replace("</head>", ANALYTICS_TAG + "</head>", 1)


def _shell() -> tuple[list[str], str]:
    """The files the web UI needs offline, and a version that changes with any of them. Without the character
    maps: they are many, and only a few East Asian PDFs need them."""
    files = sorted(f for f in STATIC.rglob("*") if f.is_file() and "cmaps" not in f.parts
                   and f.name not in ("index.html", "404.html", "sw.js", "LICENSE"))
    digest = hashlib.sha256(INDEX_HTML.encode())
    for f in files:
        digest.update(f.read_bytes())
    return ["/", *(f"/static/{f.relative_to(STATIC).as_posix()}" for f in files)], digest.hexdigest()[:16]


SHELL, SHELL_VERSION = _shell()


@api.get("/sw.js", include_in_schema=False)
def service_worker():
    """At the root, because a service worker only handles pages below its own address."""
    return FileResponse(STATIC / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@api.get("/manifest.webmanifest", include_in_schema=False)
def web_manifest():
    def icon(name: str, size: int, purpose: str = "any") -> dict:
        return {"src": f"/static/{name}", "sizes": f"{size}x{size}", "type": "image/png", "purpose": purpose}
    return JSONResponse({
        "id": "/", "name": "ManualCity", "short_name": "Manuals", "description": "The manuals of the things you own.",
        "start_url": "/", "scope": "/", "display": "standalone", "background_color": "#f6f2ea", "theme_color": "#f6f2ea",
        "icons": [icon("apple-touch-icon.png", 192), icon("icon-512.png", 512),
                  icon("icon-maskable.png", 512, "maskable")],
    }, media_type="application/manifest+json")


@api.get("/")
def index():
    return HTMLResponse(INDEX_HTML)


NOT_FOUND_HTML = (STATIC / "404.html").read_bytes()


class NotFoundPage:
    """Browsers get a ManualCity page for unknown paths instead of a bare "Not Found"; API clients keep it."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "GET" or \
                b"text/html" not in dict(scope["headers"]).get(b"accept", b""):
            return await self.app(scope, receive, send)
        replaced = False

        async def wrapped(message):
            nonlocal replaced
            if message["type"] == "http.response.start" and message["status"] == 404 and \
                    dict(message.get("headers", [])).get(b"content-type", b"").startswith(b"text/plain"):
                replaced = True
                await send({"type": "http.response.start", "status": 404, "headers": [
                    (b"content-type", b"text/html; charset=utf-8"),
                    (b"content-length", str(len(NOT_FOUND_HTML)).encode())]})
                await send({"type": "http.response.body", "body": NOT_FOUND_HTML})
            elif not replaced:
                await send(message)

        await self.app(scope, receive, wrapped)


api.mount("/", NotFoundPage(mcp_app))
app = api
