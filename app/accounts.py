"""Accounts for a server that others can sign up to (ACCOUNTS=on).

People sign in with Google or GitHub; nobody gets a password here. Each account has its own library
(see Libraries in app.main). The sign-in also approves AI apps that connect to the MCP server: /authorize
sends the user to /login?req=..., where a signed-in user allows the app and returns to it with a code.
"""

from __future__ import annotations

import base64
import hashlib
import html
import secrets
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import metrics
from app.auth import ANALYTICS_TAG, PAGE, SESSION_COOKIE, SESSION_TTL, OAuthProvider, _safe_next
from app.db import Database

STATE_TTL = 600
MAX_STATES = 500

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id         TEXT PRIMARY KEY,
    provider   TEXT NOT NULL,
    subject    TEXT NOT NULL,
    email      TEXT NOT NULL DEFAULT '',
    name       TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL,
    last_seen  DOUBLE PRECISION NOT NULL,
    UNIQUE (provider, subject)
);
"""


@dataclass(frozen=True)
class SignInProvider:
    key: str
    label: str
    client_id: str
    client_secret: str
    authorize_url: str
    token_url: str
    scope: str


@dataclass(frozen=True)
class Identity:
    subject: str
    email: str
    name: str


def providers_from_env(env: dict[str, str]) -> dict[str, SignInProvider]:
    """The sign-in providers whose client id and secret are set."""
    found = {}
    if env.get("GOOGLE_CLIENT_ID") and env.get("GOOGLE_CLIENT_SECRET"):
        found["google"] = SignInProvider(
            "google", "Google", env["GOOGLE_CLIENT_ID"], env["GOOGLE_CLIENT_SECRET"],
            "https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token",
            "openid email profile")
    if env.get("GITHUB_CLIENT_ID") and env.get("GITHUB_CLIENT_SECRET"):
        found["github"] = SignInProvider(
            "github", "GitHub", env["GITHUB_CLIENT_ID"], env["GITHUB_CLIENT_SECRET"],
            "https://github.com/login/oauth/authorize", "https://github.com/login/oauth/access_token",
            "read:user user:email")
    return found


async def fetch_identity(provider: SignInProvider, code: str, verifier: str, redirect_uri: str) -> Identity:
    """Trade the code from the provider's callback for who signed in."""
    async with httpx.AsyncClient(timeout=15, headers={"Accept": "application/json"}) as client:
        resp = await client.post(provider.token_url, data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
            "client_id": provider.client_id, "client_secret": provider.client_secret, "code_verifier": verifier})
        token = resp.json().get("access_token") if resp.status_code == 200 else None
        if not token:
            raise ValueError(f"{provider.label} did not accept the sign-in (HTTP {resp.status_code}).")
        auth = {"Authorization": f"Bearer {token}"}
        if provider.key == "google":
            info = (await client.get("https://openidconnect.googleapis.com/v1/userinfo", headers=auth)).json()
            if not info.get("sub"):
                raise ValueError("Google did not say who signed in.")
            email = info.get("email", "") if info.get("email_verified") else ""
            return Identity(str(info["sub"]), email, info.get("name") or email)
        user = (await client.get("https://api.github.com/user", headers=auth)).json()
        if not user.get("id"):
            raise ValueError("GitHub did not say who signed in.")
        emails = (await client.get("https://api.github.com/user/emails", headers=auth)).json()
        email = next((e["email"] for e in emails if isinstance(e, dict) and e.get("primary") and e.get("verified")),
                     "") if isinstance(emails, list) else ""
        return Identity(str(user["id"]), email, user.get("name") or user.get("login") or email)


TOUCH_EVERY = 600  # seconds between last_seen updates for one account


class Accounts:
    def __init__(self, db: Database, max_signups_per_day: int):
        self.max_signups_per_day = max_signups_per_day
        self._lock = threading.Lock()
        self._db = db
        db.script(SCHEMA)
        self._touched: dict[str, float] = {}

    def sign_in(self, provider: str, identity: Identity) -> str:
        """The account's id, made on first sign-in. Raises PermissionError when today's sign-ups are full."""
        now = time.time()
        with self._lock, self._db.transaction():
            rows = self._db.query("SELECT id FROM users WHERE provider = ? AND subject = ?",
                                  (provider, identity.subject))
            if rows:
                user_id = rows[0]["id"]
                self._db.execute("UPDATE users SET email = ?, name = ?, last_seen = ? WHERE id = ?",
                                 (identity.email, identity.name, now, user_id))
                metrics.SIGNINS.labels(provider).inc()
                return user_id
            today = self._db.query("SELECT COUNT(*) FROM users WHERE created_at > ?", (now - 86400,))[0][0]
            if today >= self.max_signups_per_day:
                metrics.SIGNUPS_REFUSED.inc()
                raise PermissionError("New sign-ups are full for today. Try again tomorrow.")
            user_id = secrets.token_hex(8)
            self._db.execute("INSERT INTO users (id, provider, subject, email, name, created_at, last_seen)"
                             " VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (user_id, provider, identity.subject, identity.email, identity.name, now, now))
            metrics.SIGNUPS.labels(provider).inc()
            return user_id

    def get(self, user_id: str) -> dict | None:
        rows = self._db.query("SELECT id, provider, email, name, created_at FROM users WHERE id = ?", (user_id,))
        return dict(rows[0]) if rows else None

    def count(self) -> int:
        return self._db.query("SELECT COUNT(*) FROM users")[0][0]

    def touch(self, user_id: str) -> None:
        """Note that the account is in use, at most once per TOUCH_EVERY seconds."""
        now = time.time()
        if now - self._touched.get(user_id, 0) < TOUCH_EVERY:
            return
        self._touched[user_id] = now
        self._db.execute("UPDATE users SET last_seen = ? WHERE id = ?", (now, user_id))

    def activity(self) -> dict[str, float]:
        """Accounts in total and active in the last 1, 7 and 30 days."""
        now = time.time()
        active = "COALESCE(SUM(CASE WHEN last_seen > ? THEN 1 ELSE 0 END), 0)"
        row = self._db.query(f"SELECT COUNT(*), {active}, {active}, {active} FROM users",
                             (now - 86400, now - 7 * 86400, now - 30 * 86400))[0]
        return {"users": row[0], "active_users_1d": row[1], "active_users_7d": row[2], "active_users_30d": row[3]}

    def delete(self, user_id: str) -> None:
        self._db.execute("DELETE FROM users WHERE id = ?", (user_id,))


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


PRIVACY = """<h2 style="font-size:1.1rem">Privacy</h2>
<p>ManualCity keeps what you need to use it: your name and e-mail address from Google or GitHub, the manuals
you add with their text, and the sign-ins of AI apps you connect. Nobody else can see your library. No
advertising, no tracking cookies; one cookie keeps you signed in.</p>
<p>Your files are stored on a home server in the Netherlands, run by one person as a free service, without
guarantees: keep your own copies of anything important.</p>
{analytics}<p>Delete your account in the menu and everything is removed at once: manuals, text and sign-ins.</p>
<p><a href="/">Back</a></p>"""
ANALYTICS = ("<p>Visits are counted with Umami, on the same server: pages viewed, country, browser and device type, "
             "and whether someone interacted with the page (yes or no), to tell people from bots; not what you clicked "
             "or typed. It sets no cookies and stores no IP addresses. An anonymous code, calculated from your IP "
             "address and browser, can recognise a return visit within the same calendar month, then changes.</p>"
             if ANALYTICS_TAG else "")


def accounts_router(accounts: Accounts, oauth: OAuthProvider, providers: dict[str, SignInProvider],
                    public_url: str, repo_url: str = "") -> APIRouter:
    router = APIRouter()
    secure = public_url.startswith("https://")
    states: dict[str, tuple[float, str, str, str, str]] = {}  # state: (expires, provider, verifier, req, next)

    def page(body: str, status: int = 200) -> HTMLResponse:
        return HTMLResponse(PAGE.format(body=body), status_code=status)

    def buttons(req: str, next_: str) -> str:
        query = urlencode({k: v for k, v in (("req", req), ("next", next_)) if v})
        return "".join(f'<p><a class=btn href="/auth/{p.key}?{html.escape(query)}">Continue with {p.label}</a></p>'
                       for p in providers.values())

    def footer() -> str:
        repo = f' · <a href="{html.escape(repo_url)}">Source</a>' if repo_url else ""
        return f'<p style="font-size:.85rem"><a href="/privacy">Privacy</a>{repo}</p>'

    def consent(req: str, user_id: str | None) -> HTMLResponse:
        pending = oauth.pending(req)
        if not pending:
            return page("<p class=err>This sign-in link has expired. Start connecting again from the app.</p>", 400)
        client, params = pending
        name = html.escape(client.client_name or "An app")
        host = html.escape(urlparse(str(params.redirect_uri)).netloc)
        intro = f"<p><b>{name}</b> ({host}) wants to read and add manuals in your library.</p>"
        user = accounts.get(user_id) if user_id else None
        if not user:
            return page(intro + "<p>Sign in to allow it.</p>" + buttons(req, "") + footer())
        who = html.escape(user["email"] or user["name"])
        return page(intro + f"<p>Signed in as {who}.</p>"
                    f"<form method=post action=/login><input type=hidden name=req value=\"{html.escape(req)}\">"
                    "<button>Allow</button></form>" + footer())

    @router.get("/login", include_in_schema=False)
    def login_page(request: Request, req: str = "", next: str = "/"):
        user_id = oauth.session_user(request.cookies.get(SESSION_COOKIE, ""))
        if req:
            return consent(req, user_id)
        if user_id and accounts.get(user_id):
            return RedirectResponse(_safe_next(next), status_code=303)
        return page("<p>Your own library of device manuals: upload PDFs or photograph paper pages, search every "
                    "page, and let Claude, ChatGPT or Gemini answer from them.</p>"
                    + buttons("", _safe_next(next)) + footer())

    @router.post("/login", include_in_schema=False)
    def allow(request: Request, req: str = Form("")):
        user_id = oauth.session_user(request.cookies.get(SESSION_COOKIE, ""))
        if not oauth.pending(req) or not user_id or not accounts.get(user_id):
            return consent(req, user_id)
        return RedirectResponse(oauth.approve(req, user_id), status_code=302)

    @router.get("/auth/{key}", include_in_schema=False)
    def start(key: str, req: str = "", next_: str = Query("/", alias="next")):
        provider = providers.get(key)
        if not provider:
            raise HTTPException(404, "Unknown sign-in provider.")
        now = time.time()
        for s in [s for s, v in states.items() if v[0] < now]:
            del states[s]
        while len(states) >= MAX_STATES:
            del states[next(iter(states))]
        state = secrets.token_urlsafe(24)
        verifier, challenge = _pkce()
        states[state] = (now + STATE_TTL, key, verifier, req, _safe_next(next_))
        query = {"client_id": provider.client_id, "redirect_uri": f"{public_url}/auth/{key}/callback",
                 "response_type": "code", "scope": provider.scope, "state": state,
                 "code_challenge": challenge, "code_challenge_method": "S256"}
        if key == "google":
            query["prompt"] = "select_account"
        return RedirectResponse(f"{provider.authorize_url}?{urlencode(query)}", status_code=303)

    @router.get("/auth/{key}/callback", include_in_schema=False)
    async def callback(key: str, state: str = "", code: str = "", error: str = ""):
        entry = states.pop(state, None)
        if not entry or entry[0] < time.time() or entry[1] != key:
            return page("<p class=err>This sign-in took too long or was already used.</p>"
                        "<p><a href=/login>Try again</a></p>", 400)
        _, _, verifier, req, next_ = entry
        if error or not code:
            return page("<p class=err>The sign-in was cancelled.</p><p><a href=/login>Try again</a></p>", 400)
        try:
            identity = await fetch_identity(providers[key], code, verifier, f"{public_url}/auth/{key}/callback")
            user_id = accounts.sign_in(key, identity)
        except (ValueError, httpx.HTTPError) as exc:
            return page(f"<p class=err>{html.escape(str(exc) or 'The sign-in failed.')}</p>"
                        "<p><a href=/login>Try again</a></p>", 502)
        except PermissionError as exc:
            return page(f"<p class=err>{html.escape(str(exc))}</p>", 429)
        resp = RedirectResponse(f"/login?{urlencode({'req': req})}" if req else next_, status_code=303)
        resp.set_cookie(SESSION_COOKIE, oauth.new_session(user_id), max_age=SESSION_TTL, httponly=True,
                        secure=secure, samesite="lax")
        return resp

    @router.post("/logout", include_in_schema=False)
    def logout(request: Request):
        oauth.end_session(request.cookies.get(SESSION_COOKIE, ""))
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE)
        return resp

    @router.get("/privacy", include_in_schema=False)
    def privacy():
        return page(PRIVACY.format(analytics=ANALYTICS))

    return router
