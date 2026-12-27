import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_app import mcp_call

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


def add(client, pdf, pages, **data):
    r = client.post("/api/manuals", files={"file": ("m.pdf", pdf(pages, outline=[("Start", 1)]), "application/pdf")}, data=data)
    assert r.status_code == 201, r.text
    return r.json()


def test_everything_the_offline_copy_needs_is_served(client, pdf):
    m = add(client, pdf, ["Descale the machine", "Error E15"], title="Dishwasher")
    info = client.get("/api/offline").json()
    assert [x["id"] for x in info["manuals"]] == [m["id"]] and info["version"]
    assert {"/", "/static/viewer.html", "/static/offline.js", "/static/offline-search.js"} <= set(info["shell"])
    for path in info["shell"]:
        assert client.get(path).status_code == 200, path
    content = client.get(f"/api/manuals/{m['id']}/content").json()
    assert [p["text"] for p in content["pages"]] == ["Descale the machine", "Error E15"]
    assert content["outline"][0]["title"] == "Start"


def test_app_can_be_installed(client):
    manifest = client.get("/manifest.webmanifest").json()
    assert manifest["display"] == "standalone" and {"192x192", "512x512"} <= {i["sizes"] for i in manifest["icons"]}
    for icon in manifest["icons"]:
        assert client.get(icon["src"]).status_code == 200
    worker = client.get("/sw.js")
    assert worker.headers["content-type"].startswith("text/javascript") and worker.headers["cache-control"] == "no-cache"


def test_offline_data_needs_a_sign_in(auth_client):
    assert auth_client.get("/sw.js").status_code == 200  # the browser fetches these without a session
    assert auth_client.get("/manifest.webmanifest").status_code == 200
    assert auth_client.get("/api/offline").status_code == 401
    assert auth_client.get("/api/manuals/1/content").status_code == 401


def test_servers_can_be_told_apart(client, pdf):
    """Two ManualCity connectors in one AI app: the address is in every tool and in the answers."""
    headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}
    tools = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers).json()["result"]["tools"]
    assert tools and all("own ManualCity server, localhost:8080" in t["description"] for t in tools)
    assert next(t for t in tools if t["name"] == "search_manuals")["description"].startswith("Search the text of every page")
    add(client, pdf, ["x"], title="Oven")
    assert mcp_call(client, "delete_manual", {"manual_id": 1})["content"][0]["text"].startswith("Deleted from localhost:8080: ")


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
@pytest.mark.parametrize("query", ["descale", "dishwasher descale", "gerate", "SMV4/01", "error e15", "drawings", "zzz",
                                   "descale zzz", "bosch", "!!", "filt"])
def test_offline_search_finds_what_the_server_finds(client, pdf, query):
    add(client, pdf, ["Introduction", "Descale the machine monthly", "Error E15: water in the base"],
        title="Dishwasher", brand="Bosch", model="SMV4/01")
    add(client, pdf, ["Descale the kettle", "Geräte filter " + "word " * 60 + "filter"], title="Kettle", parent_id="1",
        description="Drawings of the lid")
    info = client.get("/api/offline").json()
    pages = {m["id"]: client.get(f"/api/manuals/{m['id']}/content").json()["pages"] for m in info["manuals"]}
    script = f"""{(STATIC / 'offline-search.js').read_text()}
      const {{ manuals, pages, query }} = JSON.parse(require("fs").readFileSync(0));
      const byId = new Map(Object.entries(pages).map(([k, v]) => [+k, v]));
      console.log(JSON.stringify({{ hits: OfflineSearch.search(manuals, byId, query), named: OfflineSearch.list(manuals, query).map((m) => m.id) }}));"""
    out = subprocess.run(["node", "-e", script], input=json.dumps({"manuals": info["manuals"], "pages": pages, "query": query}),
                         capture_output=True, text=True, check=True, timeout=20)
    offline = json.loads(out.stdout)
    online = client.get("/api/search", params={"q": query}).json()["hits"]
    key = lambda h: (h["manual_id"], h["page"], h["title"])
    assert sorted(map(key, offline["hits"])) == sorted(map(key, online))
    assert offline["named"] == [m["id"] for m in client.get("/api/manuals", params={"q": query}).json()["manuals"]]
