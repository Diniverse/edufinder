// EduFinder offline support. Network first: online visitors always get the newest page and
// listings; the saved copy is only used when the network fails or takes too long.
const CACHE = "edufinder-v1";
const SHELL = ["./", "manifest.webmanifest", "icons/icon-192.png", "icons/apple-touch-icon.png"];
const DATA = "data/positions.json";
const TIMEOUT_MS = 8000;

self.addEventListener("install", e => {
  e.waitUntil((async () => {
    const c = await caches.open(CACHE);
    await c.addAll(SHELL);
    await c.add(DATA).catch(() => {});  // app still installs if the listings can't be fetched yet
    await self.skipWaiting();
  })());
});

self.addEventListener("activate", e => {
  e.waitUntil((async () => {
    for (const k of await caches.keys()) if (k.startsWith("edufinder-") && k !== CACHE) await caches.delete(k);
    await self.clients.claim();
  })());
});

self.addEventListener("fetch", e => {
  const req = e.request, url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== location.origin || !url.href.startsWith(self.registration.scope)) return;
  // one saved copy per file: filters in the address (?start=...) must not create separate copies
  const key = req.mode === "navigate" ? self.registration.scope : url.origin + url.pathname;

  const network = fetch(req.mode === "navigate" ? new Request(req.url, { cache: "no-cache" }) : req).then(async res => {
    if (res.ok) {
      const copy = res.clone();
      const c = await caches.open(CACHE);
      await c.put(key, copy).catch(() => {});  // storage full: still show the page
    }
    return res;
  });
  e.waitUntil(network.then(() => {}, () => {}));

  e.respondWith((async () => {
    const slow = new Promise(r => setTimeout(r, TIMEOUT_MS, null));
    const res = await Promise.race([network.catch(() => null), slow]);
    if (res && res.status < 500) return res;
    const saved = await (await caches.open(CACHE)).match(key);
    return saved || res || network;
  })());
});
