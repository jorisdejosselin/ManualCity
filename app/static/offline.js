// The offline copy of the library on this device: the pages of the app, every PDF and its text, in the
// browser's cache, where sw.js finds them. Off until someone turns it on, then kept up to date on every visit.
const Offline = (() => {
  const CACHE = "manualcity-offline", LIBRARY = "/offline/library.json", FLAG = "manualcity-offline";
  const supported = "serviceWorker" in navigator && "caches" in window;
  let running = null;

  const enabled = () => supported && localStorage.getItem(FLAG) === "on";
  const library = async () => (await (await caches.open(CACHE)).match(LIBRARY))?.json();

  async function get(path) {
    const res = await fetch(path, { headers: { "X-Offline-Sync": "1" }, cache: "no-cache" });
    if (!res.ok || res.redirected) throw new Error(`${path}: ${res.redirected ? "sign in first" : `error ${res.status}`}`);
    return res;
  }

  // With the date in the key, a new manual that gets the number of a deleted one is fetched again.
  const keysOf = (m) => ({ content: `/api/manuals/${m.id}/content?v=${m.added_at}`,
    thumb: `/thumbs/${m.id}.jpg?v=${m.added_at}`, file: `/files/${m.id}.pdf?v=${m.added_at}` });

  async function copy(progress) {
    const [next, me] = await Promise.all([get("/api/offline").then((r) => r.json()), get("/api/me").then((r) => r.json())]);
    const before = await library();
    const who = (x) => x?.account ? `${x.account.provider}:${x.account.email || x.account.name}` : "";
    if (before && who(before.me) !== who(me)) { await remove(); return null; } // someone else signed in
    const cache = await caches.open(CACHE);
    if (before?.version !== next.version) {
      const pages = await Promise.all(next.shell.map(async (path) => [path, await get(path)]));
      for (const [path, res] of pages) await cache.put(path, res);
    }
    const wanted = new Set([LIBRARY, ...next.shell, ...next.manuals.flatMap((m) => Object.values(keysOf(m)))]);
    const have = new Set();
    for (const req of await cache.keys()) {
      const url = new URL(req.url), key = url.pathname + url.search;
      if (wanted.has(key)) have.add(key); else await cache.delete(req);
    }
    const missed = [];
    let done = 0;
    for (const m of next.manuals) {
      progress?.(done++, next.manuals.length);
      if (!enabled()) return null; // turned off meanwhile
      const { content, thumb, file } = keysOf(m);
      try {
        if (!have.has(content)) await cache.put(content, await get(content));
        if (!have.has(file)) await cache.put(file, await get(file));
      } catch (err) {
        if (err.name === "QuotaExceededError") throw new Error("This device has no room for the whole library.");
        missed.push(m.title);
      }
      if (!have.has(thumb)) await get(thumb).then((res) => cache.put(thumb, res)).catch(() => {}); // not every PDF has one
    }
    if (!enabled()) return null;
    const result = { ...next, me, missed, saved_at: Date.now() / 1000 };
    await cache.put(LIBRARY, new Response(JSON.stringify(result), { headers: { "Content-Type": "application/json" } }));
    return result;
  }

  function sync(progress) {
    running ??= copy(progress).finally(async () => { running = null; if (!enabled()) await caches.delete(CACHE); });
    return running;
  }
  async function turnOn(progress) {
    localStorage.setItem(FLAG, "on");
    await navigator.storage?.persist?.().catch(() => {}); // ask the browser not to clear it when space runs low
    return sync(progress);
  }
  async function remove() {
    localStorage.removeItem(FLAG);
    if (supported) await caches.delete(CACHE);
  }

  if (supported) navigator.serviceWorker.register("/sw.js").catch((err) => console.warn("No offline use:", err));
  return { supported, enabled, library, sync, turnOn, remove };
})();
