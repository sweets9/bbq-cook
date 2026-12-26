/* Service worker: cache the app shell so the page loads on the LAN even if the
   server restarts; API calls always go to the network (live data).
   Every URL is relative to the worker's own location, so the same file works at
   "/" (standalone) and under a Home Assistant ingress prefix
   ("/api/hassio_ingress/<token>/"). */
const CACHE = "bbq-cook-v4";
const SHELL = ["./", "static/style.css", "static/app.js", "static/graph.js", "static/cookedit.js", "static/help.js", "static/vendor/uPlot.iife.min.js",
  "static/vendor/uPlot.min.css", "static/icons/icon.svg", "static/icons/icon-192.png", "manifest.webmanifest"];
const BASE = new URL("./", self.location).pathname;          // e.g. /api/hassio_ingress/abc/
self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL.map((u) => new URL(u, self.location).href)))
    .catch(() => {}).then(() => self.skipWaiting()));
});
self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys().then((ks) => Promise.all(ks.filter((k) => k !== CACHE).map((k) => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== self.location.origin || !url.pathname.startsWith(BASE)) return;
  const rel = url.pathname.slice(BASE.length);
  if (rel.startsWith("api/") || rel === "healthz") return;      // live data: never cached
  // network first, fall back to cache (so updates show up immediately when online);
  // only successful responses are cached (an expired ingress session must not be cached)
  e.respondWith(fetch(e.request).then((r) => {
    if (r.ok) { const copy = r.clone(); caches.open(CACHE).then((c) => c.put(e.request, copy)); }
    return r;
  }).catch(() => caches.match(e.request)));
});
self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  e.waitUntil(self.clients.matchAll({ type: "window" }).then((cs) => cs.length ? cs[0].focus() : self.clients.openWindow(BASE)));
});
