/* Scorekeep offline copy. Network first for everything: online, every
   request goes to the network (index.html revalidated with no-cache, so a
   stale page can never load and overwrite newer diary state); the cache
   answers only when the network cannot be reached. Open the app with
   ?nosw once to unregister this worker and delete its cache. */
const CACHE = 'scorekeep-offline-v1';

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil((async () => {
  const keys = await caches.keys();  // the origin is shared with other apps: only Scorekeep's caches go
  await Promise.all(keys.filter(k => k.startsWith('scorekeep-') && k !== CACHE).map(k => caches.delete(k)));
  await self.clients.claim();
})()));

self.addEventListener('fetch', e => {
  const req = e.request;
  if(req.method !== 'GET') return;
  const url = new URL(req.url);
  if(url.origin !== location.origin || !url.pathname.startsWith(new URL('./', location).pathname)) return;
  if(url.searchParams.has('nosw')) return;
  e.respondWith((async () => {
    const page = req.mode === 'navigate';
    const key = page ? new URL('./', location).href : url.origin + url.pathname;
    try {
      const resp = page ? await fetch(url.href, { cache: 'no-cache', credentials: 'same-origin' }) : await fetch(req);
      if(resp.ok){
        const copy = resp.clone();
        e.waitUntil(caches.open(CACHE).then(c => c.put(key, copy)).catch(() => {}));
      }
      return resp;
    } catch(err){
      const hit = await caches.match(key, { cacheName: CACHE });
      if(hit) return hit;
      throw err;
    }
  })());
});
