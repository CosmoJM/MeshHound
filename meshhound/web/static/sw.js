// MeshHound service worker (T-315), served at <root>/sw.js with the root and version filled in.
// It keeps the static files and an offline page, the last /api/status for that page, and shows push alerts.
// Pages are never cached: they hold one account's data, and a shared browser may be someone else's next.
const ROOT = "__ROOT__", VERSION = "__VERSION__";
const SHELL = "mh-shell-" + VERSION, STATUS = "mh-status";
const FILES = ["/static/style.css?v=" + VERSION, "/static/app.js?v=" + VERSION, "/static/mark.png",
  "/static/favicon.png", "/static/icon-192.png", "/offline"].map(p => ROOT + p);

self.addEventListener("install", e => e.waitUntil(caches.open(SHELL).then(c => c.addAll(FILES)).then(() => self.skipWaiting())));
self.addEventListener("activate", e => e.waitUntil(caches.keys()
  .then(keys => Promise.all(keys.filter(k => k.startsWith("mh-shell-") && k !== SHELL).map(k => caches.delete(k))))
  .then(() => self.clients.claim())));

self.addEventListener("fetch", e => {
  const req = e.request, url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== location.origin) return;
  if (url.pathname.startsWith(ROOT + "/static/")) {
    e.respondWith(caches.match(req).then(hit => hit || fetch(req)));
  } else if (url.pathname === ROOT + "/api/status") {
    // the last good answer, for the offline page; a logged-out answer forgets it
    e.respondWith(fetch(req).then(r => {
      if (r.ok) e.waitUntil(caches.open(STATUS).then(c => c.put(ROOT + "/api/status", r.clone())));
      else if (r.status === 401 || r.status === 403) e.waitUntil(caches.delete(STATUS));
      return r;
    }));
  } else if (req.mode === "navigate") {
    e.respondWith(fetch(req).catch(() => caches.match(ROOT + "/offline")));
  }
});

self.addEventListener("push", e => {
  let d = {};
  try { d = e.data.json(); } catch (x) { d = { body: e.data ? e.data.text() : "" }; }
  const page = typeof d.url === "string" && /^\/(?!\/)/.test(d.url) ? d.url : "/";  // only pages of this app
  e.waitUntil(self.registration.showNotification(d.title || "MeshHound", {
    body: d.body || "", icon: ROOT + "/static/icon-192.png", badge: ROOT + "/static/mark.png", data: { url: ROOT + page },
  }));
});

self.addEventListener("notificationclick", e => {
  e.notification.close();
  const url = new URL(e.notification.data.url, location.origin).href;
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(open => {
    const tab = open.find(c => c.url === url);
    return tab ? tab.focus() : self.clients.openWindow(url);
  }));
});
