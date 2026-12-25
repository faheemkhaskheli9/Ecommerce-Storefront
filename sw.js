// Caches only this site's own public static files (HTML/CSS/JS/icons), network-first so deploys show up
// immediately. API calls live on another origin and non-GET requests are never touched, so private data,
// carts and orders always go to the network.
const CACHE = 'marketday-static-v1';
const SHELL = ['offline.html', 'styles.css', 'icon-192.png'];

self.addEventListener('install', event => event.waitUntil(caches.open(CACHE).then(cache => cache.addAll(SHELL)).then(() => self.skipWaiting())));
self.addEventListener('activate', event => event.waitUntil(caches.keys()
  .then(keys => Promise.all(keys.filter(key => key !== CACHE).map(key => caches.delete(key))))
  .then(() => self.clients.claim())));

self.addEventListener('fetch', event => {
  const { request } = event;
  if (request.method !== 'GET' || new URL(request.url).origin !== self.location.origin) return;
  // Query strings can hold reset or verification tokens and never change these static files, so they are left out of the cache key.
  const key = new URL(request.url).origin + new URL(request.url).pathname;
  event.respondWith(fetch(request).then(response => {
    if (response.ok && response.type === 'basic') { const copy = response.clone(); caches.open(CACHE).then(cache => cache.put(key, copy)); }
    return response;
  }).catch(async () => (await caches.match(key)) || (request.mode === 'navigate' ? caches.match('offline.html') : Response.error())));
});
