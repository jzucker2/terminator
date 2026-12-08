// terminator's service worker, served at /sw.js (by app/web/routes.py, from this template) so
// it controls every page. It never stores pages, which hold your data and a CSRF token: pages
// always come from the network, and only when that fails does it show the offline page.
// Scripts, styles, the icon and the manifest have content-hashed addresses, so they're cached
// by full URL and kept until a new worker replaces them.
//
// CACHE names everything precached here with its hash, so it changes (and the browser installs
// a new worker) whenever any of those files changes. Bump REVISION when this logic changes in
// a way that needs a fresh cache.
const REVISION = 1;
const CACHE = "terminator-" + REVISION + "-" + {{ cache_key | tojson }};
const OFFLINE = {{ offline_url | tojson }};
const PRECACHE = {{ precache | tojson }};

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE)
      .then((cache) => cache.addAll(PRECACHE))
      .then(() => self.skipWaiting()), // take over now: pages never depend on an old cache
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    (async () => {
      for (const name of await caches.keys()) {
        if (name !== CACHE) await caches.delete(name);
      }
      // Start each page's request while the worker starts up, instead of after.
      if (self.registration.navigationPreload) {
        await self.registration.navigationPreload.enable();
      }
      await self.clients.claim();
    })(),
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return; // form posts go straight to the network
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  if (request.mode === "navigate") {
    event.respondWith(
      (async () => {
        try {
          return (await event.preloadResponse) || (await fetch(request));
        } catch (error) {
          return (await caches.match(OFFLINE)) || Response.error();
        }
      })(),
    );
    return;
  }

  // Hashed static files never change at their address: the cache first, else the network
  // (keeping a copy for next time). Anything else isn't touched.
  if (url.pathname.startsWith("/static/") && url.searchParams.has("v")) {
    event.respondWith(
      (async () => {
        const cache = await caches.open(CACHE);
        const cached = await cache.match(request);
        if (cached) return cached;
        const response = await fetch(request);
        if (response.ok) await cache.put(request, response.clone());
        return response;
      })(),
    );
  }
});
