/* AGOS service worker. Scope "/" (served by the app at /sw.js).
   - Hashed build assets (/static/v4/assets/*): cache-first; their names change with their content.
   - The app shell ("/"): network-first, the cached copy only when offline, so a deploy is seen at once.
   - Everything else, and every /api/ or /health request: never touched (no stale data, no cached secrets). */
const VERSION = "agos-v5-__BUILD__";
const SHELL = "/";
self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(VERSION).then((c) => c.add(new Request(SHELL, { cache: "reload" }))).then(() => self.skipWaiting()));
});
self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys().then((ks) => Promise.all(ks.filter((k) => k !== VERSION).map((k) => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener("fetch", (e) => {
  const r = e.request;
  if (r.method !== "GET") return;
  const u = new URL(r.url);
  if (u.origin !== location.origin) return;
  if (u.pathname.startsWith("/static/v4/assets/")) {
    e.respondWith(caches.open(VERSION).then(async (c) => (await c.match(r)) || fetch(r).then((res) => { if (res.ok) c.put(r, res.clone()); return res; })));
    return;
  }
  if (r.mode === "navigate" && u.pathname === "/") {
    e.respondWith(fetch(r).then((res) => { if (res.ok) { const copy = res.clone(); caches.open(VERSION).then((c) => c.put(SHELL, copy)); } return res; })
      .catch(() => caches.match(SHELL)));
  }
});
