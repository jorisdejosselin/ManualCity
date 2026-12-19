import json


def mcp_call(client, name, args=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args or {}}}
    r = client.post("/mcp", json=body, headers={"Accept": "application/json, text/event-stream",
                                                 "MCP-Protocol-Version": "2025-06-18"})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def test_web_upload_search_and_file(client, pdf):
    assert client.get("/healthz").json() == {"ok": True}
    assert "ManualCity" in client.get("/").text
    r = client.post("/api/manuals", files={"file": ("oven.pdf", pdf(["Pyrolytic cleaning takes two hours"]), "application/pdf")},
                    data={"title": "Oven", "category": "Kitchen"})
    assert r.status_code == 201, r.text
    mid = r.json()["id"]
    assert client.get("/api/search", params={"q": "cleaning"}).json()["hits"][0]["manual_id"] == mid
    f = client.get(f"/files/{mid}.pdf")
    assert f.headers["content-type"] == "application/pdf" and f.content.startswith(b"%PDF")
    assert client.get("/api/manuals/999").status_code == 404
    r = client.post("/api/manuals", files={"file": ("x.pdf", b"nope", "application/pdf")})
    assert r.status_code == 400 and "not a PDF" in r.json()["detail"]


def test_mcp_tools(client, pdf):
    tools = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        headers={"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"})
    names = {t["name"] for t in tools.json()["result"]["tools"]}
    assert {"search_manuals", "add_manual_from_url", "read_manual_pages", "list_manuals", "get_manual"} <= names
    client.post("/api/manuals", files={"file": ("f.pdf", pdf(["Intro", "Replace the water filter every six months"],
                                                           outline=[("Intro", 1), ("Filter", 2)]), "application/pdf")},
                data={"title": "Fridge", "brand": "Liebherr", "category": "Kitchen"})
    res = mcp_call(client, "search_manuals", {"query": "fridge water filter"})
    text = res["content"][0]["text"]
    assert "Fridge" in text and "page 2" in text and "#page=2" in text
    assert "Filter … p.2" in mcp_call(client, "get_manual", {"manual_id": 1})["content"][0]["text"]
    assert "six months" in mcp_call(client, "read_manual_pages", {"manual_id": 1, "start_page": 1, "end_page": 2})["content"][0]["text"]
    assert "Liebherr" in mcp_call(client, "list_manuals")["content"][0]["text"]
    res = mcp_call(client, "add_manual_from_url", {"url": "ftp://example.com/x.pdf", "title": "X"})
    assert res["isError"] and "http" in res["content"][0]["text"]


def test_thumbnail_of_first_page(client, pdf):
    mid = client.post("/api/manuals", files={"file": ("t.pdf", pdf(["Cover page", "Second"]), "application/pdf")},
                      data={"title": "Thumb"}).json()["id"]
    r = client.get(f"/thumbs/{mid}.jpg")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and r.content[:2] == b"\xff\xd8"
    assert client.get("/thumbs/999.jpg").status_code == 404
    client.delete(f"/api/manuals/{mid}")
    assert client.get(f"/thumbs/{mid}.jpg").status_code == 404


def test_page_keeps_its_file_inputs(client):
    """The script rewrites the contents of #drop, so a file input inside it would be lost."""
    import re
    page = client.get("/").text
    drop = re.search(r'<div class="drop" id="drop">(.*?)</div>', page).group(1)
    assert "<input" not in drop
    assert page.count('id="file"') == 1


def test_unknown_page_gets_a_page_for_browsers(client):
    r = client.get("/hello", headers={"Accept": "text/html,application/xhtml+xml"})
    assert r.status_code == 404 and r.headers["content-type"].startswith("text/html")
    assert "isn't on the shelf" in r.text and "%" not in r.text
    r = client.get("/hello")
    assert r.status_code == 404 and r.text == "Not Found"
    assert client.get("/api/manuals/999", headers={"Accept": "text/html"}).json()["detail"].startswith("There is no manual")


def test_blocked_download_asks_the_user_for_the_original(client, monkeypatch):
    import sys
    import httpx
    main = sys.modules["app.main"]
    real = httpx.AsyncClient

    async def any_host(url):
        return None

    monkeypatch.setattr(main, "_check_host", any_host)
    monkeypatch.setattr(main.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(lambda req: httpx.Response(403)), **kw))
    res = mcp_call(client, "add_manual_from_url", {"url": "https://maker.example/manual-en.pdf", "title": "X"})
    text = res["content"][0]["text"]
    assert res["isError"] and "HTTP 403" in text
    assert "https://maker.example/manual-en.pdf" in text and "Do not switch to another language" in text
