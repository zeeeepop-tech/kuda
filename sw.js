/* kuda. — the site as a phone app: it opens without internet and shows the last program it loaded.

   Pages, the events list and styles still come fresh from the internet; a copy of each stays on the phone and is
   shown when there is no connection, or when nothing arrives within 4 seconds on a weak one.
   Resized pictures (img/) and fonts are kept once loaded: their addresses change whenever they change.
   The daily Instagram pictures (social/), visitor stats and other sites are left alone.

   build.py copies this file into the site. Change VERSION whenever you change this file. */

const VERSION = "kuda-1";
const PAGES = `${VERSION}-pages`;  // pages, events, styles and icons: the newest copy of each
const FILES = `${VERSION}-files`;  // pictures and fonts
const LIMIT = { [PAGES]: 150, [FILES]: 300 };  // past this, the oldest copies are dropped so the phone doesn't fill up
const CORE = ["/", "/data/events.js", "/assets/event.css", "/manifest.webmanifest", "/apple-touch-icon.png",
  "/icon-192.png", "/favicon-32.png"];  // kept right away, so the app opens offline after a single visit
const WAIT = 4000;  // ms to wait for the internet before showing the kept copy

self.addEventListener("install", (ev) => {
  ev.waitUntil(caches.open(PAGES)
    .then((cache) => Promise.all(CORE.map((path) => cache.add(new Request(path, { cache: "no-cache" })).catch(() => {}))))
    .then(() => self.skipWaiting()));
});

self.addEventListener("activate", (ev) => {
  ev.waitUntil((async () => {
    if (self.registration.navigationPreload) await self.registration.navigationPreload.enable().catch(() => {});
    for (const name of await caches.keys()) if (!name.startsWith(`${VERSION}-`)) await caches.delete(name);
    await self.clients.claim();
  })());
});

self.addEventListener("fetch", (ev) => {
  const req = ev.request;
  if (req.method !== "GET" || (req.cache === "only-if-cached" && req.mode !== "same-origin")) return;
  const url = new URL(req.url);
  if (url.origin === location.origin) {
    if (url.pathname.startsWith("/social/")) return;
    if (url.pathname.startsWith("/img/")) return ev.respondWith(kept(ev, req));
    const page = req.mode === "navigate";
    return ev.respondWith(fresh(ev, req, page ? url.origin + url.pathname : req, page));
  }
  if (url.hostname === "fonts.gstatic.com") return ev.respondWith(kept(ev, req));
  if (url.hostname === "fonts.googleapis.com") {
    return ev.respondWith(fresh(ev, req, req.url, false, () => fetch(req.url, { mode: "cors", credentials: "omit" })));
  }
});

// The newest copy from the internet, kept for later; the kept copy when offline or when the internet is too slow
function fresh(ev, req, key, page, load = () => fetch(req)) {
  const net = Promise.resolve(page ? ev.preloadResponse : undefined)
    .then((early) => early || load())
    .then((res) => {
      if (res.ok && !res.redirected && (res.type === "basic" || res.type === "cors")) keep(ev, PAGES, key, res.clone());
      return res;
    });
  extend(ev, net);  // a slow download still finishes and updates the copy, even after the kept one was shown
  return caches.open(PAGES).then((cache) => cache.match(key)).catch(() => undefined).then((saved) => {
    if (!saved) return net.catch(() => (page ? offline() : Response.error()));
    const late = new Promise((done) => setTimeout(done, WAIT, saved));
    return Promise.race([net.then((res) => (res.status >= 500 ? saved : res), () => saved), late]);
  });
}

// Pictures and fonts: once kept, they come from the phone
function kept(ev, req) {
  return caches.open(FILES).then((cache) => cache.match(req)).catch(() => undefined).then((saved) => saved || fetch(req).then((res) => {
    if (res.ok && (res.type === "basic" || res.type === "cors")) keep(ev, FILES, req, res.clone());
    return res;
  }));
}

function keep(ev, name, key, res) {
  extend(ev, caches.open(name).then((cache) => cache.put(key, res).then(() => cache.keys()).then((keys) => {
    const old = keys.filter((k) => !CORE.includes(new URL(k.url).pathname)).slice(0, Math.max(0, keys.length - LIMIT[name]));
    return Promise.all(old.map((k) => cache.delete(k)));
  })));
}

function extend(ev, promise) {
  try { ev.waitUntil(promise.catch(() => {})); } catch (_) { /* the work still runs */ }
}

// A page never opened before, without internet
function offline() {
  return new Response(`<!DOCTYPE html><html lang="sr-Latn"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>kuda. — bez interneta</title>
<style>body{margin:0;padding:48px 24px;font:17px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;color:#0F0F0F;background:#fff}
b{display:block;margin-bottom:24px;font-size:36px;font-weight:800;letter-spacing:-.04em}b i{font-style:normal;color:#FF4D00}
a{color:inherit;font-weight:700;text-underline-offset:3px}</style></head>
<body><b>kuda<i>.</i></b><p>Nema interneta, a ova stranica još nije sačuvana na telefonu.</p>
<p><a href="/">Otvori sačuvani program</a></p></body></html>`, { headers: { "Content-Type": "text/html; charset=utf-8" } });
}
