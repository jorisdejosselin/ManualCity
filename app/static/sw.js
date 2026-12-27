// Service worker: with an offline copy on this device (see offline.js) the library keeps working when the
// server cannot be reached. Without one it only passes requests on.
importScripts("/static/offline-search.js");

const CACHE = "manualcity-offline";
const LIBRARY = "/offline/library.json";
const PATIENCE = 4000; // ms to wait for the server when there is a copy to show instead
const MATCH = { ignoreSearch: true, ignoreVary: true };

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));

self.addEventListener("fetch", (e) => {
  const req = e.request, url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== location.origin || req.headers.has("x-offline-sync")) return;
  const path = url.pathname;
  if (/^\/(files|thumbs)\/\d+\.\w+$/.test(path)) e.respondWith(savedFirst(req, url));
  else if (path === "/" || path.startsWith("/static/")) e.respondWith(serverFirst(req, () => saved(path)));
  else if (path === "/api/me" || path === "/api/search" || /^\/api\/manuals(\/\d+)?$/.test(path))
    e.respondWith(serverFirst(req, () => answer(url)));
});

const saved = async (path) => (await caches.open(CACHE)).match(path, MATCH);

// Files never change under the same number and added_at, so the copy is as good as the server's.
async function savedFirst(req, url) {
  const copy = await saved(url.pathname);
  if (!copy) return fetch(req);
  // Phones hand a PDF to another app, which fetches it again without this worker and forgets the page.
  if (req.mode === "navigate" && !url.searchParams.has("original"))
    return Response.redirect(`/static/viewer.html?id=${url.pathname.match(/\d+/)[0]}`, 302);
  return part(req, copy);
}

async function part(req, copy) {
  const range = /^bytes=(\d+)-(\d*)$/.exec(req.headers.get("range") || "");
  if (!range) return copy;
  const blob = await copy.blob(), start = +range[1];
  const end = Math.min(range[2] ? +range[2] : Infinity, blob.size - 1);
  if (start > end) return new Response(null, { status: 416, headers: { "Content-Range": `bytes */${blob.size}` } });
  const headers = new Headers(copy.headers);
  headers.set("Content-Range", `bytes ${start}-${end}/${blob.size}`);
  headers.set("Content-Length", String(end - start + 1));
  return new Response(blob.slice(start, end + 1), { status: 206, headers });
}

// A server whose web pages are only for the home network answers 403 elsewhere, and a proxy in front of a
// stopped server 502 to 504: both mean the same to the reader as no connection.
const unreachable = (res) => res.status === 403 || (res.status >= 502 && res.status <= 504);

async function serverFirst(req, fallback) {
  const network = fetch(req).catch(() => null);
  const slow = new Promise((done) => setTimeout(done, PATIENCE, "slow"));
  let res = await Promise.race([network, slow]);
  if (res && res !== "slow" && !unreachable(res)) return res;
  const copy = await fallback();
  if (copy) return copy;
  if (res === "slow") res = await network;
  return res || Response.error();
}

async function answer(url) {
  const library = await (await saved(LIBRARY))?.json();
  if (!library) return null;
  const json = (body, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { "Content-Type": "application/json", "X-Offline-Copy": String(library.saved_at) } });
  const { manuals, categories, me } = library;
  if (url.pathname === "/api/me") return json(me);
  const query = url.searchParams.get("q") || "";
  if (url.pathname === "/api/manuals") return json({ manuals: OfflineSearch.list(manuals, query), categories });
  if (url.pathname === "/api/search") {
    const pages = new Map();
    await Promise.all(manuals.map(async (m) => pages.set(m.id, (await content(m.id)).pages)));
    return json({ hits: OfflineSearch.search(manuals, pages, query, +(url.searchParams.get("limit") || 20)) });
  }
  const manual = manuals.find((m) => m.id === +url.pathname.split("/").pop());
  if (!manual) return json({ detail: "This manual is not in the offline copy." }, 404);
  return json({ ...manual, outline: (await content(manual.id)).outline,
    extras: manuals.filter((m) => m.parent_id === manual.id) });
}

async function content(id) {
  const res = await saved(`/api/manuals/${id}/content`);
  return res ? res.json() : { outline: [], pages: [] };
}
