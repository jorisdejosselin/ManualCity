import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlparse

MCP_HEADERS = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


def register(c):
    r = c.post("/register", json={"redirect_uris": [REDIRECT], "client_name": "Claude",
                                  "token_endpoint_auth_method": "none",
                                  "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]})
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def start_login(c, client_id):
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    r = c.get("/authorize", params={"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
                                    "code_challenge": challenge, "code_challenge_method": "S256", "state": "xyz",
                                    "resource": "http://localhost:8080/mcp"}, follow_redirects=False)
    assert r.status_code == 302, r.text
    login = urlparse(r.headers["location"])
    assert login.path == "/login"
    return parse_qs(login.query)["req"][0], verifier


def test_full_oauth_flow(auth_client):
    c = auth_client
    r = c.post("/mcp", json=LIST, headers=MCP_HEADERS)
    assert r.status_code == 401 and "resource_metadata" in r.headers["www-authenticate"]
    meta = c.get("/.well-known/oauth-protected-resource/mcp").json()
    assert meta["resource"] == "http://localhost:8080/mcp"
    assert c.get("/.well-known/oauth-authorization-server").json()["registration_endpoint"].endswith("/register")

    client_id = register(c)
    req, verifier = start_login(c, client_id)
    page = c.get("/login", params={"req": req})
    assert page.status_code == 200 and "Claude" in page.text and "claude.ai" in page.text

    bad = c.post("/login", data={"req": req, "password": "wrong"}, follow_redirects=False)
    assert bad.status_code == 401 and "Wrong password" in bad.text
    ok = c.post("/login", data={"req": req, "password": "correct horse"}, follow_redirects=False)
    assert ok.status_code == 302
    back = urlparse(ok.headers["location"])
    assert f"{back.scheme}://{back.netloc}{back.path}" == REDIRECT
    q = parse_qs(back.query)
    assert q["state"] == ["xyz"]
    assert c.get("/login", params={"req": req}).status_code == 400  # the request is used up

    form = {"grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": REDIRECT,
            "client_id": client_id, "code_verifier": verifier}
    tokens = c.post("/token", data=form).json()
    assert tokens["token_type"] == "Bearer" and tokens["refresh_token"]
    assert c.post("/token", data=form).status_code == 400  # a code works once

    auth = {**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"}
    assert "search_manuals" in c.post("/mcp", json=LIST, headers=auth).text

    new = c.post("/token", data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
                                 "client_id": client_id}).json()
    assert new["access_token"] != tokens["access_token"]
    assert c.post("/mcp", json=LIST, headers=auth).status_code == 401  # rotated away
    assert c.post("/token", data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
                                  "client_id": client_id}).status_code == 400
    auth2 = {**MCP_HEADERS, "Authorization": f"Bearer {new['access_token']}"}
    assert c.post("/mcp", json=LIST, headers=auth2).status_code == 200

    r = c.post("/revoke", data={"token": new["refresh_token"], "client_id": client_id,
                                    "client_secret": ""})
    assert r.status_code == 200, r.text
    assert c.post("/mcp", json=LIST, headers=auth2).status_code == 401


def test_wrong_verifier_and_unknown_login(auth_client):
    c = auth_client
    client_id = register(c)
    req, _ = start_login(c, client_id)
    code = parse_qs(urlparse(c.post("/login", data={"req": req, "password": "correct horse"},
                                    follow_redirects=False).headers["location"]).query)["code"][0]
    r = c.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                               "client_id": client_id, "code_verifier": "x" * 50})
    assert r.status_code == 400
    assert c.post("/login", data={"req": "nope", "password": "correct horse"}).status_code == 400


def test_public_route_reaches_only_mcp_and_oauth(split_client):
    c = split_client
    cf = {"x-manuals-route": "public"}
    for path in ("/", "/healthz", "/api/manuals", "/files/1.pdf", "/thumbs/1.jpg", "/static/x", "/mcpx", "/loginx"):
        assert c.get(path, headers=cf).status_code == 403, path
    assert c.post("/mcp", json=LIST, headers={**MCP_HEADERS, **cf}).status_code == 401
    assert c.get("/.well-known/oauth-authorization-server", headers=cf).status_code == 200
    assert c.get("/login", params={"req": "x"}, headers=cf).status_code == 400
    assert c.get("/", headers={}).status_code == 200  # at home everything answers


def test_no_password_means_no_auth(client):
    assert client.post("/mcp", json=LIST, headers=MCP_HEADERS).status_code == 200
    assert client.get("/login").status_code in (404, 405)


def test_web_ui_needs_sign_in(auth_client):
    c = auth_client
    assert c.get("/healthz").status_code == 200
    r = c.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/"
    for path in ("/api/manuals", "/files/1.pdf", "/thumbs/1.jpg", "/static/x", "/api/docs"):
        assert c.get(path).status_code == 401, path
    assert c.post("/api/manuals", files={"file": ("a.pdf", b"%PDF", "application/pdf")}).status_code == 401

    page = c.get("/login", params={"next": "/"})
    assert page.status_code == 200 and "Sign in" in page.text
    bad = c.post("/login", data={"password": "wrong", "next": "/"}, follow_redirects=False)
    assert bad.status_code == 401 and "Wrong password" in bad.text
    assert "manuals_session" not in c.cookies

    ok = c.post("/login", data={"password": "correct horse", "next": "//evil.example/x"}, follow_redirects=False)
    assert ok.status_code == 303 and ok.headers["location"] == "/"
    cookie = ok.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert c.get("/api/manuals").status_code == 200
    assert "ManualCity" in c.get("/").text

    c.post("/logout", follow_redirects=False)
    assert c.get("/api/manuals").status_code == 401


def test_mcp_token_does_not_come_from_web_session(auth_client):
    c = auth_client
    c.post("/login", data={"password": "correct horse"})
    assert c.get("/api/manuals").status_code == 200
    assert c.post("/mcp", json=LIST, headers=MCP_HEADERS).status_code == 401


def test_api_token_and_mcp_access_token_open_the_rest_api(token_client):
    c = token_client
    assert c.get("/api/manuals", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get("/api/manuals", headers={"Authorization": "Bearer s3cret-token"}).status_code == 200
    client_id = register(c)
    req, verifier = start_login(c, client_id)
    code = parse_qs(urlparse(c.post("/login", data={"req": req, "password": "correct horse"},
                                    follow_redirects=False).headers["location"]).query)["code"][0]
    tokens = c.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                    "client_id": client_id, "code_verifier": verifier}).json()
    assert c.get("/api/manuals", headers={"Authorization": f"Bearer {tokens['access_token']}"}).status_code == 200
    instructions = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
        headers={**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"}).json()["result"]["instructions"]
    assert "$MANUALS_API_TOKEN" in instructions and "s3cret-token" not in instructions
