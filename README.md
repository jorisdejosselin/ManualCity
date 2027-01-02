<p align="center"><img src="docs/banner.png" alt="A pixel-art city whose towers are stacks of manuals, with appliances for houses and a robot reading a manual on the street" width="100%"></p>

# ManualCity

**Try it at [manualcity.cc](https://manualcity.cc)**: free, sign in with Google or GitHub. Or [run it yourself](#quick-start).

A library for the manuals of the things you own, built so an AI assistant can use it.

Connect it to Claude, ChatGPT or Gemini as an MCP server, then ask "how do I descale the dishwasher?" or "what does error E15 mean on the washer?". The assistant searches your manuals, reads the pages it needs and answers with a link that opens the PDF at the right page. It can also fill the library for you: ask it to add the manual for your oven, and it finds the official PDF on the manufacturer's site and adds it.

<p align="center"><img src="docs/demo/demo.gif" alt="Asking an AI assistant about error E15 on the dishwasher: it searches the manuals, answers with a link and the PDF opens at that page. Then it is asked whether the coffee machine can be descaled with vinegar, and the library behind it is searched" width="800"></p>

- **Full-text search per page**, with the PDF's own table of contents.
- **Add manuals in three ways:** upload a PDF, give a link, or photograph paper pages. Photos are straightened, cleaned and OCR'd into a searchable PDF.
- **Extras:** installation sheets, quick guides and leaflets are kept with the manual they belong to. Sheets that are mostly drawings get a written description, so they can be found too.
- **Remote MCP server with OAuth sign-in**, so it works as a custom connector in claude.ai, ChatGPT and Gemini, and in CLI agents such as Claude Code.
- **A web UI** for browsing, searching, uploading and scanning, also from a phone.
- **Works offline:** install it as an app and keep a copy of your manuals on your phone or laptop, with search and a PDF viewer.
- One container and one data folder: no database server, no external services. A server for many people can keep its data in [Postgres](#postgres) instead.

## Quick start

To use it without installing anything, sign in at [manualcity.cc](https://manualcity.cc). To run your own:

```sh
mkdir manualcity && cd manualcity
curl -O https://raw.githubusercontent.com/jorisdejosselin/ManualCity/main/docker-compose.yml
curl -o .env https://raw.githubusercontent.com/jorisdejosselin/ManualCity/main/.env.example
# set MANUALS_PASSWORD (and PUBLIC_URL if it will not run on localhost) in .env
docker compose up -d
```

Open http://localhost:8080 and sign in with the password.

Or with `docker run`:

<!-- x-release-please-start-version -->
```sh
docker run -d --name manualcity -p 8080:8080 -v manualcity-data:/data \
  -e MANUALS_PASSWORD='choose-a-long-password' -e PUBLIC_URL=http://localhost:8080 \
  ghcr.io/jorisdejosselin/manualcity:0.2.0
```
<!-- x-release-please-end -->

The image runs on linux/amd64 and linux/arm64 (Raspberry Pi 4 and newer).

Everything is kept in the Docker volume `manualcity-data`. To back it up: `docker compose stop`, `docker compose cp manualcity:/data ./backup`, `docker compose start`. To use a folder of your own instead, mount it on `/data` and make it writable for the container's user first: `mkdir data && sudo chown 10001 data`.

## Connect an AI assistant

**On manualcity.cc:** add `https://manualcity.cc/mcp` as a custom connector, sign in with Google or GitHub and allow the app to use your library.

**On your own server** the MCP endpoint is `<PUBLIC_URL>/mcp`. When a client connects, it opens a sign-in page that asks for `MANUALS_PASSWORD`; after that the client stays signed in (access tokens last an hour and renew themselves for 90 days).

- **claude.ai, ChatGPT, Gemini:** add a custom connector (MCP server) with the URL `https://manuals.example.com/mcp`. These apps connect from their own servers, so `PUBLIC_URL` must be an HTTPS address reachable from the internet. See [Exposing it to the internet](#exposing-it-to-the-internet).
- **Claude Code:** `claude mcp add --transport http manuals https://manuals.example.com/mcp`
- **Other clients** that support remote MCP servers over streamable HTTP work the same way.

Tools the assistant gets:

| Tool | What it does |
|---|---|
| `search_manuals` | Search every page; returns snippets and links to the page |
| `list_manuals` | The collection, filtered by words or category |
| `get_manual` | Details, extras and table of contents of one manual |
| `read_manual_pages` | The text of a page range (at most 30 pages) |
| `add_manual_from_url` | Download a PDF from a link and index it |
| `update_manual` | Change title, brand, model, category, notes, description or parent |
| `delete_manual` | Remove a manual |

The server also gives the assistant instructions: search before answering, cite the page, look for the manufacturer's original PDF before scanning paper, and check the collection so it does not add a manual twice.

If one AI app is connected to several ManualCity servers, each server gives its address in its title, tools and answers. An AI app keeps the tool descriptions it got when it connected: refresh the connector to see new ones. Disconnect a server you do not use, so the assistant cannot pick it.

## Use it offline

Open the web UI, choose **Offline** and then **Save all manuals**. The browser keeps every PDF and its text on that device and updates the copy whenever you open the library. **Install app** (on an iPhone: Share, Add to Home Screen) puts it among your apps. Browsers only allow this over HTTPS or on localhost.

The copy is used when the server cannot be reached, and also when it answers 403, as with a web UI that is only open to your home network. Links to PDFs from an AI assistant then open from the copy too, at the right page. Adding and changing manuals needs the server. Signing out removes the copy.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `MANUALS_PASSWORD` | *(empty)* | Password for the web UI, the REST API and the MCP sign-in. Without it everything is open: only for localhost. |
| `PUBLIC_URL` | `http://localhost:8080` | The address clients reach the server at. Used in links and as the OAuth issuer. |
| `OCR_LANGS` | `eng` | Tesseract languages for scans, joined with `+`, e.g. `nld+eng`. The image has `eng nld deu fra spa ita`; build with `--build-arg OCR_PACKAGES="eng pol"` for others. |
| `API_TOKEN` | *(empty)* | Static bearer token for scripts and CLI agents that use the REST API. |
| `WEB_AUTH` | `on` | `off` leaves the web UI and REST API without sign-in while the MCP server keeps OAuth. Only when the UI is reachable from a trusted network alone. |
| `PUBLIC_ROUTE_HEADER` | `x-manuals-route` | See split routing below. |
| `MAX_MB` | `150` | Largest upload or download. |
| `DATA_DIR` | `/data` | Where the SQLite databases, PDFs and thumbnails live. Back up this folder. |
| `DATABASE_URL` | *(empty)* | Keep everything but the PDFs and thumbnails in this Postgres database, see [Postgres](#postgres). Empty for SQLite. |
| `PORT` | `8080` | Port inside the container. |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Proxies whose `X-Forwarded-*` headers are trusted (uvicorn's `--forwarded-allow-ips`). |
| `ALLOW_PRIVATE_URLS` | `on` | `off` refuses links that resolve to private network addresses. Always off with accounts. |
| `SCAN_WORKERS` | `2` | Photo scans processed at the same time. |

## A server for others: accounts

With `ACCOUNTS=on` people sign in with Google or GitHub and each gets a private library of their own, with its own MCP connection. Nobody has a password; `MANUALS_PASSWORD`, `API_TOKEN` and `WEB_AUTH` are ignored.

| Variable | Default | Meaning |
|---|---|---|
| `ACCOUNTS` | `off` | `on` for sign-up with Google or GitHub and a library per account. |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | *(empty)* | A Google OAuth client (web application) with redirect URI `$PUBLIC_URL/auth/google/callback`. |
| `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET` | *(empty)* | A GitHub OAuth app with callback URL `$PUBLIC_URL/auth/github/callback`. At least one provider is required. |
| `QUOTA_MB` | `500` | PDF storage per account. |
| `MAX_SIGNUPS_PER_DAY` | `50` | New accounts per 24 hours; returning users always get in. |
| `MIN_FREE_MB` | `1024` | Uploads stop while the disk has less free space than this. |
| `TOTAL_MB` | `0` | All libraries together may hold at most this much; `0` for no limit. Set it when the disk is shared. |
| `UMAMI_WEBSITE_ID` | *(empty)* | Adds the [Umami](https://umami.is) script `/stats/s.js` to every page, and marks sessions where someone interacted with `engaged` = `yes`; your proxy must serve Umami under `/stats/`. `/privacy` then mentions it. |
| `METRICS_PORT` | `0` | Serves Prometheus metrics at `/metrics` on this port, apart from the web server: sign-ups, active accounts (1, 7, 30 days), uploads, searches, MCP tool calls, responses per status class, manuals and bytes stored. Keep the port off the internet; `0` for off. |
| `REPO_URL` | this repository | The "Source" link on the sign-in page. |

Each library lives in `$DATA_DIR/users/<id>/`. People delete their account and everything in it from the account menu; `/privacy` says what is kept. Links to manuals are never fetched from private network addresses, also after a redirect. PDFs and thumbnails are sent with `Cache-Control: private`, so a CDN in front never serves one account's files to another.

## Postgres

SQLite is the default and the right choice for one person or a household: nothing to run, and one folder to back up. Postgres suits a server with accounts where you already run Postgres and want its backups and tooling. Set `DATABASE_URL`, for example `postgresql://manualcity:password@db:5432/manualcity`, and the server makes its tables at the first start. PDFs and thumbnails stay in `DATA_DIR`, so back up both.

```sql
CREATE ROLE manualcity LOGIN PASSWORD 'choose-a-password';
CREATE DATABASE manualcity OWNER manualcity;
```

All accounts share the tables. Every query names the account, and row-level security makes Postgres itself refuse rows of any other account. That does not hold for superusers, so with `ACCOUNTS=on` the server refuses to start as one; the `POSTGRES_USER` of the Postgres Docker image is a superuser.

**Moving from SQLite:** stop the server, then copy the data into the empty Postgres database and start the server with the same `DATA_DIR` and the new `DATABASE_URL`:

```sh
docker compose stop
docker compose run --rm -e DATABASE_URL=postgresql://manualcity:password@db:5432/manualcity \
  manualcity python -m app.migrate
```

It copies everything or nothing, checks the counts, and only reads the SQLite files. People stay signed in and AI apps stay connected. To go back, unset `DATABASE_URL`; what was added in the meantime is then only in Postgres.

## Exposing it to the internet

Put it behind a reverse proxy that terminates HTTPS (Caddy, Traefik, nginx, a Cloudflare Tunnel) and set `PUBLIC_URL` to that HTTPS address. With `MANUALS_PASSWORD` set, every path needs a sign-in except `/healthz` and the OAuth endpoints. Choose a long password: it is the only thing between the internet and your library.

**Split routing (optional).** If you would rather keep the web UI on your home network or VPN and expose only what AI apps need, route only these paths from the internet: `/mcp`, `/.well-known/`, `/authorize`, `/token`, `/register`, `/revoke` and `/login`. Have the proxy set the header `X-Manuals-Route: public` on that route; the app then answers 403 to any other path carrying it, as a second line of defence. With the UI unreachable from outside you may set `WEB_AUTH=off` for convenience at home. Caddy example:

```caddyfile
manuals.example.com {
	@ai path /mcp /mcp/* /.well-known/* /authorize /token /register /revoke /login
	handle @ai {
		reverse_proxy manualcity:8080 {
			header_up X-Manuals-Route public
		}
	}
	respond 404
}
```

## REST API

The web UI uses a small JSON API, documented at `/api/docs`. Scripts sign in with `Authorization: Bearer $API_TOKEN`:

```sh
# a PDF from disk
curl -H "Authorization: Bearer $MANUALS_API_TOKEN" -F file=@oven.pdf -F title="Oven HBG7" \
  -F brand=Bosch -F category=Kitchen https://manuals.example.com/api/manuals
# phone photos of paper pages, in order, into one OCR'd PDF
curl -H "Authorization: Bearer $MANUALS_API_TOKEN" -F photos=@p1.jpg -F photos=@p2.jpg \
  -F title="Heat pump wiring sheet" -F parent_id=12 https://manuals.example.com/api/scans
```

When `API_TOKEN` is set, the MCP instructions tell a CLI agent to send it from the environment variable `MANUALS_API_TOKEN`, so the agent can upload files from your disk without seeing the token.

## Development

```sh
python3.15 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
# also on Postgres: the URL of a superuser, for whom the tests make and drop databases of their own
docker run -d --rm --name manualcity-test -e POSTGRES_PASSWORD=test -p 127.0.0.1:5432:5432 postgres:19.0-alpine
TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:5432/postgres .venv/bin/python -m pytest -q
# the PDF viewer (PDF.js), copied into app/static/pdfjs
npm ci --omit=optional --ignore-scripts && npm run vendor
DATA_DIR=tmp/data .venv/bin/uvicorn app.main:app --reload --port 8080
```

Scanning needs `tesseract` on the PATH for OCR (`brew install tesseract`, `apt install tesseract-ocr`); without it scans become PDFs without searchable text.

| Path | Contents |
|---|---|
| `app/main.py` | FastAPI app, REST API, MCP tools, sign-in gates |
| `app/store.py` | One library: adding, changing and searching manuals, PDFs and thumbnails |
| `app/index.py` | Metadata, page text and full-text search, in SQLite (FTS5) or Postgres |
| `app/db.py` | Connections, the Postgres tables and row-level security |
| `app/migrate.py` | Copies SQLite data into Postgres |
| `app/scan.py` | Page detection and straightening (OpenCV), OCR to PDF (Tesseract) |
| `app/auth.py` | OAuth provider (dynamic client registration, PKCE, refresh rotation) and web sessions |
| `app/accounts.py` | Accounts: Google and GitHub sign-in, consent for AI apps, privacy page |
| `app/static/sw.js`, `offline*.js`, `viewer.html` | The offline copy: service worker, saving, search in the browser, PDF viewer |
| `app/static/index.html` | The whole web UI |

`docs/demo/record.sh` records the demo above again, from a real run of the app with made-up manuals. The conversation in it is in `docs/demo/chat.json`: real answers that Claude gave through the MCP server, shown in a plain chat window. `docs/demo/record.sh --ask` asks the questions again.

Releases: commits follow [Conventional Commits](https://www.conventionalcommits.org), and [release-please](https://github.com/googleapis/release-please) keeps a release pull request open with the next version and changelog. Merging it creates the GitHub release and publishes `ghcr.io/jorisdejosselin/manualcity` for amd64 and arm64.

## License

[MIT](LICENSE). The banner, logo and icons were made with [PixelLab](https://www.pixellab.ai).
