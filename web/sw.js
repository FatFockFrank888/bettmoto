// BettMoto service worker (installerbar app). Två regler:
//  * appens skal (sidan, manifest, ikoner) cachas vid installation -> appen öppnas även utan nät;
//  * data.json och sidan hämtas ALLTID från nätet först (färska odds/förslag), cachen används bara
//    som reserv när nätet saknas - då visar appen senast hämtade data i stället för en tom sida.
// CACHE-namnet byts vid varje sajtbygge (__BUILD_ID__ ersätts av src/site_export.py), så en ny version
// tar över direkt och gamla filer rensas.
const CACHE = "bettmoto-__BUILD_ID__";
const SHELL = ["./", "./index.html", "./manifest.webmanifest", "./icons/icon-192.png", "./icons/icon-512.png",
               "./icons/maskable-512.png", "./icons/apple-touch-icon.png", "./icons/favicon-32.png"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(caches.keys()
    .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  const url = new URL(req.url);
  // Bara GET mot vår egen sajt - "Ta spelet" (POST till Apps Script) och extern bilddata rörs aldrig.
  if (req.method !== "GET" || url.origin !== self.location.origin) return;
  // no-cache: förbi webbläsarens HTTP-cache (GitHub Pages skickar max-age=600) - alltid senaste versionen
  // från servern när nätet finns (granskningsfynd), cachen används bara offline.
  event.respondWith(
    fetch(req, {cache: "no-cache"}).then((resp) => {
      if (resp.ok) {
        const copy = resp.clone();
        const key = url.pathname.endsWith("data.json") ? url.origin + url.pathname : req;   // utan ?t=
        caches.open(CACHE).then((c) => c.put(key, copy));
      }
      return resp;
    }).catch(() => caches.match(url.pathname.endsWith("data.json") ? url.origin + url.pathname : req)
      .then((hit) => hit || caches.match("./index.html")))
  );
});
