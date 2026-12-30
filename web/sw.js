/* Pato Service Worker — caches app shell only. Never caches or queues commands. */
const SHELL_CACHE = "pato-shell-v2";
const SHELL_ASSETS = [
  "/",
  "/styles.css",
  "/manifest.webmanifest",
  "/icons/pato.svg",
  "/icons/pato-192.png",
  "/icons/pato-512.png",
  "/js/api.js",
  "/js/duck.js",
  "/js/speech.js",
  "/js/panels.js",
  "/js/explorer_companion.js",
  "/js/app.js",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(SHELL_CACHE)
      .then((cache) => cache.addAll(SHELL_ASSETS))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys.filter((k) => k !== SHELL_CACHE).map((k) => caches.delete(k))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  const url = new URL(req.url);

  // Never intercept or queue non-GET mutations or SSE streams.
  if (req.method !== "GET") {
    event.respondWith(
      fetch(req).catch(
        () =>
          new Response(
            JSON.stringify({
              error: "offline",
              queued: false,
              message: "Offline — commands are never queued or replayed on reconnect.",
            }),
            { status: 503, headers: { "Content-Type": "application/json" } }
          )
      )
    );
    return;
  }

  if (url.pathname.startsWith("/api/")) {
    event.respondWith(
      fetch(req).catch(
        () =>
          new Response(
            JSON.stringify({
              error: "offline",
              queued: false,
              message: "Pato service is unreachable.",
            }),
            { status: 503, headers: { "Content-Type": "application/json" } }
          )
      )
    );
    return;
  }

  event.respondWith(
    caches.match(req).then((cached) => {
      const networkFetch = fetch(req)
        .then((res) => {
          if (res.ok && url.origin === self.location.origin) {
            const copy = res.clone();
            caches.open(SHELL_CACHE).then((cache) => cache.put(req, copy));
          }
          return res;
        })
        .catch(() => cached || caches.match("/"));
      return cached || networkFetch;
    })
  );
});
