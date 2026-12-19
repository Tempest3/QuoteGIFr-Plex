// Cloudflare Worker for gifs.quotegifr.com, in front of the R2 bucket `quotegifr`.
//
// - /g/{id}.{gif|mp4|webp} is served from R2 (binding BUCKET) and cached at the edge for a day.
// - If the object is gone (taken off R2 to make room), it redirects to the app's
//   /r/{id}.{fmt}, which re-renders the clip from its stored recipe and puts it back on R2.
// - Every view is reported to the app (POST /api/hits/{id}), which keeps a per-day count and the
//   last access time; clips accessed longest ago are the first taken off R2 when it's full.
//   Not counted: the app's own share page (?from=page), HEAD requests, and video range requests
//   after the first one.
//
// Settings (Worker > Settings > Variables and Secrets / Bindings):
//   BUCKET   R2 bucket binding to `quotegifr`
//   APP_URL  https://www.quotegifr.com
//   HIT_KEY  secret; the same value as HIT_KEY in the QuoteGIFr container

const KEY = /^\/g\/([0-9a-f]{32})\.(gif|mp4|webp)$/;
const EDGE_TTL = 86400; // how long the edge keeps a copy; after eviction a link can work this long from cache

export default {
  async fetch(request, env, ctx) {
    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response("method not allowed", { status: 405, headers: { allow: "GET, HEAD" } });
    }
    const url = new URL(request.url);
    const m = url.pathname.match(KEY);
    if (!m) return new Response("not found", { status: 404 });
    const [, id, fmt] = m;
    const key = `g/${id}.${fmt}`;
    const app = (env.APP_URL || "https://www.quotegifr.com").replace(/\/+$/, "");

    // Range requests (video seeking) go straight to R2; whole files go through the edge cache.
    const range = request.headers.get("range");
    const ranged = range !== null;
    const counts = request.method === "GET" && url.searchParams.get("from") !== "page"
      && (!ranged || /^bytes=0-/.test(range));
    const count = () => {
      if (!counts) return;
      if (!env.HIT_KEY) {
        console.log("view not counted: the HIT_KEY secret isn't set on this Worker");
        return;
      }
      ctx.waitUntil(fetch(`${app}/api/hits/${id}`, { method: "POST", headers: { "x-hit-key": env.HIT_KEY.trim() } })
        .then((r) => {
          if (r.status !== 204) {
            const why = { 403: " (HIT_KEY differs from the container's, or the container has none)",
                          404: " (the app doesn't know this clip)" }[r.status] || "";
            console.log(`view of ${id} not counted: app answered HTTP ${r.status}${why}`);
          }
        })
        .catch((e) => console.log(`view of ${id} not counted: ${e}`)));
    };
    const cache = caches.default;
    const cacheKey = new Request(`${url.origin}${url.pathname}`, { method: "GET" });
    if (!ranged) {
      const hit = await cache.match(cacheKey);
      if (hit) {
        count();
        return request.method === "HEAD" ? new Response(null, hit) : hit;
      }
    }

    const obj = await env.BUCKET.get(key, ranged ? { range: request.headers, onlyIf: request.headers } : {});
    if (obj === null) {
      // Off R2: let the app make it again (the app counts that view). Not cached, so the next
      // view sees it once it's back.
      return new Response(null, {
        status: 302,
        headers: { location: `${app}/r/${id}.${fmt}`, "cache-control": "no-store" },
      });
    }

    count();

    const headers = new Headers();
    obj.writeHttpMetadata(headers); // content-type, cache-control (immutable), content-disposition
    headers.set("etag", obj.httpEtag);
    headers.set("accept-ranges", "bytes");

    if (ranged) {
      if (!("body" in obj) || !obj.body) return new Response(null, { status: 304, headers });
      const r = obj.range;
      if (r && (r.offset !== undefined || r.suffix !== undefined)) {
        const start = r.suffix !== undefined ? obj.size - r.suffix : r.offset;
        const end = r.length !== undefined ? start + r.length - 1 : obj.size - 1;
        headers.set("content-range", `bytes ${start}-${end}/${obj.size}`);
        return new Response(request.method === "HEAD" ? null : obj.body, { status: 206, headers });
      }
      return new Response(request.method === "HEAD" ? null : obj.body, { headers });
    }

    const res = new Response(obj.body, { headers });
    const toCache = res.clone();
    toCache.headers.set("cache-control", `public, max-age=${EDGE_TTL}`);
    ctx.waitUntil(cache.put(cacheKey, toCache));
    return request.method === "HEAD" ? new Response(null, res) : res;
  },
};
