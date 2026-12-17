import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from tests.test_auth import LIST, MCP_HEADERS, REDIRECT, register, start_login


def sign_in(c: TestClient, req: str = "", next_: str = "/") -> None:
    """Go through the GitHub sign-in with the faked provider; leaves the session cookie on the client."""
    r = c.get("/auth/github", params={"req": req, "next": next_} if req else {"next": next_}, follow_redirects=False)
    assert r.status_code == 303
    gh = urlparse(r.headers["location"])
    assert gh.netloc == "github.com"
    q = parse_qs(gh.query)
    assert q["redirect_uri"] == ["http://localhost:8080/auth/github/callback"] and q["code_challenge_method"] == ["S256"]
    back = c.get("/auth/github/callback", params={"state": q["state"][0], "code": "the-code"}, follow_redirects=False)
    assert back.status_code == 303, back.text
    assert c.cookies.get("manuals_session")
    return back.headers["location"]


def mcp_call(c: TestClient, token: str, name: str, **args) -> str:
    r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": args}},
               headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    return r.json()["result"]["content"][0]["text"]


def test_sign_in_page_and_redirect(accounts_app):
    c, _, _ = accounts_app
    r = c.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/"
    page = c.get("/login")
    assert "Continue with GitHub" in page.text and "Google" not in page.text and "password" not in page.text.lower()
    assert c.get("/api/manuals").status_code == 401
    assert c.get("/privacy").status_code == 200
    assert sign_in(c, next_="/") == "/"
    me = c.get("/api/me").json()
    assert me["accounts"] and me["account"]["email"] == "user1@example.com" and me["quota"] == 1024 * 1024
    assert c.get("/auth/github/callback", params={"state": "made-up", "code": "x"}).status_code == 400


def test_libraries_are_separate(accounts_app, pdf, tmp_path):
    c, who, main = accounts_app
    sign_in(c)
    up = c.post("/api/manuals", files={"file": ("a.pdf", pdf(["Descale the dishwasher"]), "application/pdf")})
    assert up.status_code == 201, up.text
    manual_id = up.json()["id"]
    assert c.get(f"/files/{manual_id}.pdf").headers["cache-control"].startswith("private")
    assert c.get(f"/thumbs/{manual_id}.jpg").headers["cache-control"].startswith("private")

    other = TestClient(main.app)
    who["id"] = "2"
    sign_in(other)
    assert other.get("/api/manuals").json()["manuals"] == []
    assert other.get(f"/files/{manual_id}.pdf").status_code == 404
    assert other.get("/api/search", params={"q": "dishwasher"}).json()["hits"] == []
    # the same PDF may be in two libraries
    assert other.post("/api/manuals", files={"file": ("a.pdf", pdf(["Descale the dishwasher"]), "application/pdf")}).status_code == 201

    assert len(c.get("/api/manuals").json()["manuals"]) == 1
    assert c.delete("/api/me").status_code == 200
    assert c.get("/api/manuals").status_code == 401
    assert len(other.get("/api/manuals").json()["manuals"]) == 1
    who["id"] = "1"
    sign_in(c)  # a new, empty account
    assert c.get("/api/manuals").json()["manuals"] == []


def test_quota(accounts_app, pdf):
    c, _, main = accounts_app
    sign_in(c)
    c.get("/api/me")  # opens the library
    for store in main.libraries._open.values():
        store.quota = 10
    r = c.post("/api/manuals", files={"file": ("a.pdf", pdf(["Some text"]), "application/pdf")})
    assert r.status_code == 400 and "limit" in r.json()["detail"]


def test_mcp_consent_uses_the_signed_in_library(accounts_app, pdf):
    c, who, main = accounts_app
    client_id = register(c)
    req, verifier = start_login(c, client_id)
    page = c.get("/login", params={"req": req})
    assert "Claude" in page.text and "Continue with GitHub" in page.text and "Allow" not in page.text
    assert c.post("/login", data={"req": req}).status_code == 200  # not signed in: nothing approved
    assert sign_in(c, req=req) == f"/login?req={req}"
    consent = c.get("/login", params={"req": req})
    assert "user1@example.com" in consent.text and "Allow" in consent.text
    ok = c.post("/login", data={"req": req}, follow_redirects=False)
    assert ok.status_code == 302
    code = parse_qs(urlparse(ok.headers["location"]).query)["code"][0]
    tokens = c.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                    "client_id": client_id, "code_verifier": verifier}).json()
    c.post("/api/manuals", files={"file": ("a.pdf", pdf(["Error E15 means a leak"]), "application/pdf")})

    assert "E15" in mcp_call(c, tokens["access_token"], "search_manuals", query="E15")
    other = TestClient(main.app)
    who["id"] = "2"
    sign_in(other)
    req2, verifier2 = start_login(other, client_id)
    code2 = parse_qs(urlparse(other.post("/login", data={"req": req2}, follow_redirects=False).headers["location"]).query)["code"][0]
    tokens2 = other.post("/token", data={"grant_type": "authorization_code", "code": code2, "redirect_uri": REDIRECT,
                                         "client_id": client_id, "code_verifier": verifier2}).json()
    assert "No page matches" in mcp_call(other, tokens2["access_token"], "search_manuals", query="E15")
    assert "empty" in mcp_call(other, tokens2["access_token"], "list_manuals")
    # refresh keeps the user
    new = c.post("/token", data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
                                 "client_id": client_id}).json()
    assert "E15" in mcp_call(c, new["access_token"], "search_manuals", query="E15")


def test_links_to_private_networks_are_refused(accounts_app):
    c, _, _ = accounts_app
    sign_in(c)
    for url in ("http://127.0.0.1/x.pdf", "http://192.168.178.1/a.pdf", "http://localhost:8080/files/1.pdf",
                "http://[::1]/a.pdf", "file:///etc/passwd"):
        r = c.post("/api/manuals/from-url", json={"url": url})
        assert r.status_code == 400, url


def test_daily_sign_up_limit(auth_db):
    import pytest
    from app.accounts import Accounts, Identity
    accounts = Accounts(auth_db, max_signups_per_day=1)
    first = accounts.sign_in("github", Identity("1", "", "One"))
    with pytest.raises(PermissionError):
        accounts.sign_in("github", Identity("2", "", "Two"))
    assert accounts.sign_in("github", Identity("1", "", "One again")) == first  # returning users still get in


def test_total_limit(accounts_app, pdf, monkeypatch):
    c, _, main = accounts_app
    sign_in(c)
    assert c.post("/api/manuals", files={"file": ("b.pdf", pdf(["First"]), "application/pdf")}).status_code == 201
    monkeypatch.setattr(main, "TOTAL_BYTES", 1)
    r = c.post("/api/manuals", files={"file": ("a.pdf", pdf(["Some text"]), "application/pdf")})
    assert r.status_code == 400 and "out of room" in r.json()["detail"]


def test_analytics_tag_only_with_website_id(monkeypatch):
    import importlib

    import app.auth as auth
    monkeypatch.setenv("UMAMI_WEBSITE_ID", "abc-123")
    on = importlib.reload(auth)
    assert 'src="/stats/s.js" data-website-id="abc-123"' in on.PAGE
    assert "umami.identify({ engaged: 'yes' })" in on.PAGE.format(body="")
    monkeypatch.delenv("UMAMI_WEBSITE_ID")
    off = importlib.reload(auth)
    assert "/stats/s.js" not in off.PAGE and "umami" not in off.PAGE


def _metric(name: str, **labels: str) -> float:
    from prometheus_client import REGISTRY
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_usage_metrics(accounts_app, pdf):
    c, who, main = accounts_app
    from app import metrics
    metrics.set_snapshot(main._usage)  # fresh snapshot for this test's data directory
    before = {k: _metric(k, **lb) for k, lb in [
        ("manualcity_signups_total", {"provider": "github"}), ("manualcity_signins_total", {"provider": "github"}),
        ("manualcity_uploads_total", {"kind": "pdf"}), ("manualcity_searches_total", {"via": "web"}),
        ("manualcity_http_responses_total", {"area": "api", "status": "2xx"}),
        ("manualcity_account_deletions_total", {})]}
    sign_in(c)
    c.post("/api/manuals", files={"file": ("a.pdf", pdf(["Descale the dishwasher"]), "application/pdf")})
    c.get("/api/search", params={"q": "descale"})
    c.get("/healthz")
    sign_in(c)
    who["id"] = "2"
    c.cookies.clear()
    sign_in(c)
    c.delete("/api/me")

    def grew(name, by, **lb):
        assert _metric(name, **lb) - before[name] == by, name

    grew("manualcity_signups_total", 2, provider="github")
    grew("manualcity_signins_total", 1, provider="github")
    grew("manualcity_uploads_total", 1, kind="pdf")
    grew("manualcity_searches_total", 1, via="web")
    grew("manualcity_account_deletions_total", 1)
    assert _metric("manualcity_http_responses_total", area="api", status="2xx") - before[
        "manualcity_http_responses_total"] == 3
    text = metrics.render()
    assert "manualcity_users 1.0" in text and "manualcity_active_users_1d 1.0" in text
    assert "manualcity_manuals 1.0" in text and "manualcity_stored_bytes" in text
    assert metrics.area("/mcp") == "mcp" and metrics.area("/auth/github/callback") == "auth"


def test_add_from_link_follows_redirects(accounts_app, pdf, monkeypatch):
    """A real download over HTTP: each hop is checked, and the PDF ends up searchable."""
    c, who, main = accounts_app
    sign_in(c)
    data = pdf(["Turn on the child lock"])

    class Site(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/old":
                self.send_response(302)
                self.send_header("Location", "/oven.pdf")
                self.end_headers()
                return
            found = self.path == "/oven.pdf"
            self.send_response(200 if found else 404)
            self.send_header("Content-Type", "application/pdf")
            self.end_headers()
            self.wfile.write(data if found else b"")

        def log_message(self, *args):
            pass

    checked = []

    async def allow(url):  # the test site is on localhost, which the real check refuses
        checked.append(urlparse(url).path)

    monkeypatch.setattr(main, "_check_host", allow)
    site = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{site.server_port}"
    try:
        r = c.post("/api/manuals/from-url", json={"url": f"{base}/old", "title": "Oven"})
        assert r.status_code == 201, r.text
        assert checked == ["/old", "/oven.pdf"]
        assert r.json()["title"] == "Oven"
        r = c.post("/api/manuals/from-url", json={"url": f"{base}/gone.pdf"})
        assert r.status_code == 400 and "HTTP 404" in r.text
    finally:
        site.shutdown()
        site.server_close()
    assert len(c.get("/api/manuals").json()["manuals"]) == 1
