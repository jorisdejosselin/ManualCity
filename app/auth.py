"""OAuth for the MCP server: dynamic client registration, a sign-in page, tokens in the database.

Web AI apps (claude.ai, ChatGPT, Gemini) register themselves at /register, send the user to /authorize,
which redirects to /login; after the right password the user returns to the app with a code that the
app trades for tokens at /token. The same password, entered at /login without a pending request,
gives the browser a session cookie for the web UI and REST API.

Every code, token and session belongs to a user id: "owner" on a single-user server with a password,
the account's id on a server with accounts (see app.accounts, which brings its own sign-in pages).
"""

from __future__ import annotations

import asyncio
import hmac
import html
import json
import os
import secrets
import time
from urllib.parse import urlparse

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from app.db import Database

ACCESS_TTL = 3600
REFRESH_TTL = 90 * 24 * 3600
CODE_TTL = 300
LOGIN_TTL = 600
SESSION_TTL = 90 * 24 * 3600
SESSION_COOKIE = "manuals_session"
FAIL_DELAY = 1.0
MAX_PENDING = 200

# For SQLite and Postgres alike: SQLite reads these types as REAL and INTEGER.
SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id TEXT PRIMARY KEY, info TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL);
CREATE TABLE IF NOT EXISTS oauth_codes (code TEXT PRIMARY KEY, data TEXT NOT NULL, expires_at DOUBLE PRECISION NOT NULL);
CREATE TABLE IF NOT EXISTS oauth_tokens (
    token TEXT PRIMARY KEY, kind TEXT NOT NULL, client_id TEXT NOT NULL, scopes TEXT NOT NULL,
    resource TEXT, expires_at BIGINT, pair TEXT NOT NULL, user_id TEXT NOT NULL DEFAULT 'owner');
CREATE INDEX IF NOT EXISTS oauth_tokens_pair ON oauth_tokens(pair);
CREATE TABLE IF NOT EXISTS web_sessions (
    token TEXT PRIMARY KEY, expires_at BIGINT NOT NULL, user_id TEXT NOT NULL DEFAULT 'owner');
"""
OWNER = "owner"


class OAuthProvider:
    """OAuthAuthorizationServerProvider. With a password, for one user who proves themselves with it;
    without one, whoever signs in elsewhere is approved through approve(req, user_id)."""

    def __init__(self, db: Database, password: str, public_url: str):
        self.password = password.encode()
        self.public_url = public_url.rstrip("/")
        self._db = db
        db.script(SCHEMA)
        for table in ("oauth_tokens", "web_sessions"):  # databases from before accounts
            db.add_column(table, "user_id", f"TEXT NOT NULL DEFAULT '{OWNER}'")
        self._pending: dict[str, tuple[float, OAuthClientInformationFull, AuthorizationParams]] = {}

    # ---- clients -------------------------------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        rows = self._db.query("SELECT info FROM oauth_clients WHERE client_id = ?", (client_id,))
        return OAuthClientInformationFull.model_validate_json(rows[0][0]) if rows else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self._db.execute("INSERT INTO oauth_clients (client_id, info, created_at) VALUES (?, ?, ?) ON CONFLICT (client_id)"
                          " DO UPDATE SET info = excluded.info, created_at = excluded.created_at",
                          (client_info.client_id, client_info.model_dump_json(), time.time()))

    # ---- authorization -------------------------------------------------------------------------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        now = time.time()
        for key in [k for k, (t, _, _) in self._pending.items() if t < now]:
            del self._pending[key]
        while len(self._pending) >= MAX_PENDING:
            del self._pending[next(iter(self._pending))]
        req = secrets.token_urlsafe(24)
        self._pending[req] = (now + LOGIN_TTL, client, params)
        return f"{self.public_url}/login?req={req}"

    def pending(self, req: str) -> tuple[OAuthClientInformationFull, AuthorizationParams] | None:
        entry = self._pending.get(req)
        if not entry or entry[0] < time.time():
            return None
        return entry[1], entry[2]

    def check_password(self, password: str) -> bool:
        return bool(self.password) and hmac.compare_digest(password.encode(), self.password)

    def approve(self, req: str, user_id: str = OWNER) -> str:
        """Issue a code for a pending request; returns the URL that sends the user back to the app."""
        _, client, params = self._pending.pop(req)
        code = secrets.token_urlsafe(32)
        data = AuthorizationCode(
            code=code, scopes=params.scopes or [], expires_at=time.time() + CODE_TTL, client_id=client.client_id,
            code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly, resource=params.resource,
            subject=user_id)
        self._db.execute("INSERT INTO oauth_codes (code, data, expires_at) VALUES (?, ?, ?)",
                          (code, data.model_dump_json(), data.expires_at))
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str
                                      ) -> AuthorizationCode | None:
        rows = self._db.query("SELECT data FROM oauth_codes WHERE code = ?", (authorization_code,))
        if not rows:
            return None
        code = AuthorizationCode.model_validate_json(rows[0][0])
        return code if code.client_id == client.client_id else None

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        used = self._db.execute("DELETE FROM oauth_codes WHERE code = ?", (authorization_code.code,))
        if not used:
            raise TokenError("invalid_grant", "This code was already used.")
        return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource,
                           authorization_code.subject or OWNER)

    # ---- tokens --------------------------------------------------------------------------------

    def _issue(self, client_id: str, scopes: list[str], resource: str | None, user_id: str) -> OAuthToken:
        now = int(time.time())
        pair = secrets.token_hex(8)
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self._db.transaction():
            self._db.execute("DELETE FROM oauth_tokens WHERE expires_at < ?", (now,))
            self._db.execute("DELETE FROM oauth_codes WHERE expires_at < ?", (now,))
            for token, kind, ttl in ((access, "access", ACCESS_TTL), (refresh, "refresh", REFRESH_TTL)):
                self._db.execute("INSERT INTO oauth_tokens (token, kind, client_id, scopes, resource, expires_at,"
                                 " pair, user_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                 (token, kind, client_id, json.dumps(scopes), resource, now + ttl, pair, user_id))
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, refresh_token=refresh,
                          scope=" ".join(scopes) or None)

    def _load(self, token: str, kind: str) -> tuple | None:
        rows = self._db.query("SELECT client_id, scopes, resource, expires_at, user_id FROM oauth_tokens "
                         "WHERE token = ? AND kind = ?", (token, kind))
        if not rows or rows[0][3] < time.time():
            return None
        return rows[0]

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        row = self._load(refresh_token, "refresh")
        if not row or row[0] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=row[0], scopes=json.loads(row[1]), resource=row[2],
                            expires_at=row[3], subject=row[4])

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        await self.revoke_token(refresh_token)
        return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource,
                           refresh_token.subject or OWNER)

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self._load(token, "access")
        if not row:
            return None
        return AccessToken(token=token, client_id=row[0], scopes=json.loads(row[1]), resource=row[2],
                           expires_at=row[3], subject=row[4])

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self._db.execute("DELETE FROM oauth_tokens WHERE pair IN (SELECT pair FROM oauth_tokens WHERE token = ?)",
                         (token.token,))

    def access_token_user(self, token: str) -> str | None:
        row = self._load(token, "access")
        return row[4] if row else None

    def access_token_valid(self, token: str) -> bool:
        return self.access_token_user(token) is not None

    def forget_user(self, user_id: str) -> None:
        """End every session and token of a user."""
        with self._db.transaction():
            self._db.execute("DELETE FROM oauth_tokens WHERE user_id = ?", (user_id,))
            self._db.execute("DELETE FROM web_sessions WHERE user_id = ?", (user_id,))

    # ---- web sessions --------------------------------------------------------------------------

    def new_session(self, user_id: str = OWNER) -> str:
        now = int(time.time())
        token = secrets.token_urlsafe(32)
        with self._db.transaction():
            self._db.execute("DELETE FROM web_sessions WHERE expires_at < ?", (now,))
            self._db.execute("INSERT INTO web_sessions (token, expires_at, user_id) VALUES (?, ?, ?)",
                             (token, now + SESSION_TTL, user_id))
        return token

    def session_user(self, token: str) -> str | None:
        if not token:
            return None
        rows = self._db.query("SELECT user_id FROM web_sessions WHERE token = ? AND expires_at >= ?",
                         (token, int(time.time())))
        return rows[0][0] if rows else None

    def session_valid(self, token: str) -> bool:
        return self.session_user(token) is not None

    def end_session(self, token: str) -> None:
        self._db.execute("DELETE FROM web_sessions WHERE token = ?", (token,))


# ---- login page ----------------------------------------------------------------------------------

PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ManualCity · Sign in</title>
<link rel="icon" href="data:image/png;base64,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">
<style>
body{{font-family:system-ui,sans-serif;background:#f4f1ea;color:#222;display:grid;place-items:center;min-height:100vh;margin:0}}
main{{background:#fff;padding:2rem;border-radius:12px;box-shadow:0 2px 12px #0002;max-width:22rem;width:calc(100% - 2rem)}}
h1{{font-size:1.3rem;margin:0 0 .5rem}} p{{color:#555;line-height:1.4}} .err{{color:#b00020}}
input{{width:100%;box-sizing:border-box;padding:.6rem;font-size:1rem;margin:.5rem 0 1rem;border:1px solid #bbb;border-radius:6px}}
button{{width:100%;padding:.7rem;font-size:1rem;background:#2d5a3d;color:#fff;border:0;border-radius:6px;cursor:pointer}}
a.btn{{display:block;text-align:center;padding:.7rem;font-size:1rem;background:#2d5a3d;color:#fff;border-radius:6px;text-decoration:none}}
</style></head><body><main>
<h1><img src="data:image/png;base64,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" alt="" width=32 height=32 style="vertical-align:-6px;margin-right:6px;image-rendering:pixelated">ManualCity</h1>
{body}
</main></body></html>"""

# Umami analytics, served first-party under /stats/ by the gateway. Off unless UMAMI_WEBSITE_ID is set.
UMAMI_WEBSITE_ID = os.environ.get("UMAMI_WEBSITE_ID", "").strip()
# Tells people from bots: after a real tap, key press or scroll and 10 seconds on the page, the session gets one
# property, engaged = yes. What was pressed is never sent. /privacy describes it.
ENGAGED_JS = """(function () {
  var acted = false, sent = false;
  function mark() {
    if (sent || !acted || performance.now() < 10000 || !window.umami) return;
    sent = true;
    window.umami.identify({ engaged: 'yes' });
  }
  ['pointerdown', 'keydown', 'wheel', 'touchmove'].forEach(function (type) {
    addEventListener(type, function (e) { if (e.isTrusted) { acted = true; mark(); } }, { passive: true });
  });
  setTimeout(mark, 10000);
})();"""
ANALYTICS_TAG = (f'<script defer src="/stats/s.js" data-website-id="{html.escape(UMAMI_WEBSITE_ID)}"></script>'
                 f"<script>{ENGAGED_JS}</script>" if UMAMI_WEBSITE_ID else "")
# PAGE is filled in with str.format, so the braces in the script are doubled.
PAGE = PAGE.replace("</head>", ANALYTICS_TAG.replace("{", "{{").replace("}", "}}") + "</head>", 1)



def _safe_next(target: str) -> str:
    """Only paths on this site, so the login page cannot send the browser elsewhere."""
    return target if target.startswith("/") and not target.startswith("//") and "\\" not in target else "/"


def login_router(provider: OAuthProvider, web_login: bool = True) -> APIRouter:
    router = APIRouter()
    secure = provider.public_url.startswith("https://")

    def web_form(next_: str, error: str = "") -> HTMLResponse:
        err = f"<p class=err>{html.escape(error)}</p>" if error else ""
        body = (f"<p>Sign in to your manuals.</p>{err}"
                f"<form method=post action=/login><input type=hidden name=next value=\"{html.escape(next_)}\">"
                "<label for=pw>Password</label>"
                "<input id=pw type=password name=password autocomplete=current-password autofocus required>"
                "<button>Sign in</button></form>")
        return HTMLResponse(PAGE.format(body=body), status_code=401 if error else 200)

    def form(req: str, error: str = "") -> HTMLResponse:
        pending = provider.pending(req)
        if not pending:
            return HTMLResponse(PAGE.format(body="<p class=err>This sign-in link has expired. "
                                                 "Start connecting again from the app.</p>"), status_code=400)
        client, params = pending
        name = html.escape(client.client_name or "An app")
        host = html.escape(urlparse(str(params.redirect_uri)).netloc)
        err = f"<p class=err>{html.escape(error)}</p>" if error else ""
        body = (f"<p><b>{name}</b> ({host}) wants to read and add manuals in your collection.</p>{err}"
                f"<form method=post action=/login><input type=hidden name=req value=\"{html.escape(req)}\">"
                "<label for=pw>Password</label>"
                "<input id=pw type=password name=password autocomplete=current-password autofocus required>"
                "<button>Allow</button></form>")
        return HTMLResponse(PAGE.format(body=body), status_code=401 if error else 200)

    @router.get("/login", include_in_schema=False)
    def login_page(req: str = "", next: str = "/"):
        if not req and web_login:
            return web_form(_safe_next(next))
        return form(req)

    @router.post("/login", include_in_schema=False)
    async def login(request: Request, req: str = Form(""), password: str = Form(""), next: str = Form("/")):
        if not req and web_login:
            if not provider.check_password(password):
                await asyncio.sleep(FAIL_DELAY)
                return web_form(_safe_next(next), "Wrong password.")
            resp = RedirectResponse(_safe_next(next), status_code=303)
            resp.set_cookie(SESSION_COOKIE, provider.new_session(), max_age=SESSION_TTL, httponly=True,
                            secure=secure, samesite="lax")
            return resp
        if not provider.pending(req):
            return form(req)
        if not provider.check_password(password):
            await asyncio.sleep(FAIL_DELAY)
            return form(req, "Wrong password.")
        return RedirectResponse(provider.approve(req), status_code=302)

    @router.post("/logout", include_in_schema=False)
    def logout(request: Request):
        provider.end_session(request.cookies.get(SESSION_COOKIE, ""))
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE)
        return resp

    return router
