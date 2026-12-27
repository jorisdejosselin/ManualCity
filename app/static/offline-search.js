// The search of app/store.py and app/index.py over the offline copy: the same words, the beginning of words,
// all words on a page or else any of them, and hits in a snippet between [[ and ]].
globalThis.OfflineSearch = (() => {
  const WORD = /(?:[\p{L}\p{N}][\u0300-\u036f]*)+/gu;
  const SNIPPET_WORDS = 24, MAX_QUERY_WORDS = 20;
  const NAMES = ["title", "brand", "model", "category", "notes"];

  const fold = (word) => word.toLowerCase().normalize("NFD").replace(/\p{Mn}/gu, "");
  const wordsOf = (text) => (text.match(WORD) || []).map(fold).filter(Boolean);
  const queryWords = (query) => [...new Set(wordsOf(query))].slice(0, MAX_QUERY_WORDS);
  const named = (manual, word) => NAMES.some((k) => wordsOf(manual[k] || "").some((w) => w.startsWith(word)));

  function list(manuals, query) {
    const words = queryWords(query);
    return manuals.filter((m) => words.every((w) => named(m, w)));
  }

  function snippet(text, words) {
    const spans = [...text.matchAll(WORD)].map((m) => [m.index, m.index + m[0].length, fold(m[0])]);
    const hits = new Map();
    spans.forEach(([, , word], i) => {
      const found = words.filter((w) => word.startsWith(w));
      if (found.length) hits.set(i, found);
    });
    if (!hits.size) return "";
    const at = [...hits.keys()], near = (i) => at.filter((j) => j >= i && j < i + SNIPPET_WORDS);
    let first = 0, most = 0;
    for (const i of at) {
      const different = new Set(near(i).flatMap((j) => hits.get(j))).size;
      if (different > most) [first, most] = [i, different];
    }
    const last = near(first).at(-1);
    const start = Math.max(0, Math.min(first - Math.floor((SNIPPET_WORDS - (last - first + 1)) / 2), spans.length - SNIPPET_WORDS));
    const end = Math.min(spans.length, start + SNIPPET_WORDS);
    let out = start ? " … " : "", pos = start ? spans[start][0] : 0;
    for (let i = start; i < end; i++) {
      const [a, b] = spans[i], word = text.slice(a, b);
      out += text.slice(pos, a) + (hits.has(i) ? `[[${word}]]` : word);
      pos = b;
    }
    return out + (end === spans.length ? text.slice(pos) : " … ");
  }

  // Pages with the words, best first: rare words and words that are often on the page count most.
  function find(manuals, pages, words, anyWord, limit) {
    const rows = [], seenOn = words.map(() => 0);
    let total = 0;
    for (const m of manuals) {
      for (const { page, text } of [{ page: 0, text: m.description || "" }, ...(pages.get(m.id) || [])]) {
        if (!text) continue;
        total++;
        const here = wordsOf(text), counts = words.map((w) => here.filter((x) => x.startsWith(w)).length);
        counts.forEach((n, i) => { if (n) seenOn[i]++; });
        if (anyWord ? counts.some(Boolean) : counts.every(Boolean)) rows.push({ m, page, text, counts, length: here.length });
      }
    }
    const mean = rows.reduce((n, r) => n + r.length, 0) / (rows.length || 1);
    for (const r of rows) r.score = r.counts.reduce((sum, n, i) => sum + Math.log(1 + total / (seenOn[i] || 1))
      * (n * 2.2) / (n + 1.2 * (0.25 + 0.75 * r.length / mean)), 0);
    return rows.sort((a, b) => b.score - a.score).slice(0, limit);
  }

  function search(manuals, pages, query, limit = 20) {
    const words = queryWords(query);
    if (!words.length) return [];
    let hits = [];
    if (words.length > 1) { // words that name a manual choose the manual, the others are looked for in it
      let chosen = null;
      const others = [];
      for (const w of words) {
        const both = (chosen || manuals).filter((m) => named(m, w));
        if (both.length) chosen = both; else others.push(w);
      }
      if (chosen) hits = find(chosen, pages, others.length ? others : words, false, limit);
    }
    if (!hits.length) hits = find(manuals, pages, words, false, limit);
    if (!hits.length && words.length > 1) hits = find(manuals, pages, words, true, limit);
    return hits.map(({ m, page, text }) => {
      const parent = m.parent_id && manuals.find((p) => p.id === m.parent_id);
      return { manual_id: m.id, title: parent ? `${parent.title} · ${m.title}` : m.title, page: Math.max(1, page),
        snippet: snippet(text, words) };
    });
  }

  return { list, search };
})();
