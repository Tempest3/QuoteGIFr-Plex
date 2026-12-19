"""Publishing finished renders to Cloudflare R2 (S3 API), so share links outlive the local cache.

A tiny SigV4 client over httpx instead of boto3: we only need PUT, DELETE and HEAD of small objects.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import logging
from pathlib import Path
from urllib.parse import quote

import httpx

log = logging.getLogger(__name__)

IMMUTABLE = "public, max-age=31536000, immutable"


class PublishError(RuntimeError):
    pass


class PublishUnreachable(PublishError):
    """R2 couldn't be reached at all (DNS, network): not the clip's fault."""


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def sign_v4(method: str, host: str, path: str, headers: dict[str, str], payload_sha256: str,
            access_key: str, secret_key: str, now: dt.datetime, region: str = "auto",
            service: str = "s3") -> dict[str, str]:
    """Headers (including Authorization) for an AWS SigV4-signed request with no query string."""
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = amz_date[:8]
    all_headers = {k.lower(): v.strip() for k, v in headers.items()}
    all_headers.update({"host": host, "x-amz-date": amz_date, "x-amz-content-sha256": payload_sha256})
    names = sorted(all_headers)
    canonical = "\n".join([
        method, quote(path, safe="/-_.~"), "",
        "".join(f"{n}:{all_headers[n]}\n" for n in names),
        ";".join(names), payload_sha256,
    ])
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = _hmac(_hmac(_hmac(_hmac(("AWS4" + secret_key).encode(), day), region), service), "aws4_request")
    sig = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    out = {k: v for k, v in all_headers.items() if k != "host"}
    out["authorization"] = (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
                            f"SignedHeaders={';'.join(names)}, Signature={sig}")
    return out


class R2Publisher:
    def __init__(self, account_id: str, access_key: str, secret_key: str, bucket: str, public_base_url: str,
                 http: httpx.Client | None = None, timeout_s: float = 60):
        self.host = f"{account_id}.r2.cloudflarestorage.com"
        self.bucket = bucket
        self.public_base = public_base_url.rstrip("/")
        self._ak, self._sk = access_key, secret_key
        self._http = http or httpx.Client(timeout=timeout_s)

    @staticmethod
    def key_for(rid: str, fmt: str) -> str:
        return f"g/{rid}.{fmt}"

    def public_url(self, key: str) -> str:
        return f"{self.public_base}/{key}"

    def _request(self, method: str, key: str, body: bytes = b"", headers: dict[str, str] | None = None) -> httpx.Response:
        path = f"/{self.bucket}/{key}"
        signed = sign_v4(method, self.host, path, headers or {}, hashlib.sha256(body).hexdigest(),
                         self._ak, self._sk, dt.datetime.now(dt.timezone.utc))
        try:
            return self._http.request(method, f"https://{self.host}{quote(path, safe='/-_.~')}",
                                      content=body or None, headers=signed)
        except httpx.TransportError as e:
            raise PublishUnreachable(f"R2 unreachable: {type(e).__name__}") from e
        except httpx.HTTPError as e:
            raise PublishError(f"R2 {method} failed: {type(e).__name__}") from e

    def put_file(self, path: Path, key: str, content_type: str, download_name: str | None = None) -> str:
        """Upload a file; returns its public URL."""
        headers = {"content-type": content_type, "cache-control": IMMUTABLE}
        if download_name:
            headers["content-disposition"] = f'inline; filename="{download_name}"'
        r = self._request("PUT", key, path.read_bytes(), headers)
        if r.status_code != 200:
            raise PublishError(f"R2 upload failed: HTTP {r.status_code} {_s3_error(r)}")
        return self.public_url(key)

    def delete(self, key: str) -> None:
        r = self._request("DELETE", key)
        if r.status_code not in (200, 204, 404):
            raise PublishError(f"R2 delete failed: HTTP {r.status_code} {_s3_error(r)}")

    def exists(self, key: str) -> bool:
        r = self._request("HEAD", key)
        if r.status_code == 200:
            return True
        if r.status_code == 404:
            return False
        raise PublishError(f"R2 check failed: HTTP {r.status_code}")

    def close(self) -> None:
        self._http.close()


def _s3_error(r: httpx.Response) -> str:
    """The <Code> from an S3 XML error body, never the whole body."""
    text = r.text[:2000]
    a, b = text.find("<Code>"), text.find("</Code>")
    return text[a + 6:b] if a >= 0 and b > a else ""


# --- render bookkeeping ---------------------------------------------------------------------

MAX_ATTEMPTS = 5
MEDIA_TYPES = {"gif": "image/gif", "mp4": "video/mp4", "webp": "image/webp"}


def make_publisher(settings) -> R2Publisher | None:
    if not settings.r2_enabled:
        return None
    return R2Publisher(settings.r2_account_id, settings.r2_access_key_id,
                       settings.r2_secret_access_key.get_secret_value(), settings.r2_bucket,
                       settings.r2_public_base_url)


def usage(conn) -> dict:
    row = conn.execute("SELECT COUNT(*) AS n, COALESCE(SUM(bytes), 0) AS bytes FROM renders"
                       " WHERE published_url IS NOT NULL").fetchone()
    return {"count": row["n"], "bytes": row["bytes"]}


def publish_render(conn, settings, publisher: R2Publisher, rid: str, rendering: bool = False) -> str | None:
    """Upload a finished render's cached file. Returns the public URL, or None if it was skipped.

    Failures are recorded on the row (and retried later by retry_pending) rather than raised,
    because the clip still works from the local cache.
    """
    row = conn.execute("SELECT status, bytes, published_url, json_extract(recipe_json, '$.fmt') AS fmt"
                       " FROM renders WHERE id = ?", (rid,)).fetchone()
    if row is None or row["status"] != ("running" if rendering else "done"):
        return None
    if row["published_url"]:
        return row["published_url"]
    path = settings.renders_dir / f"{rid}.{row['fmt']}"
    if not path.exists():
        return None
    size = path.stat().st_size
    key = R2Publisher.key_for(rid, row["fmt"])
    try:
        if not make_room(conn, settings, publisher, size, keep=rid):
            _fail(conn, rid, "larger than the whole R2 storage cap (R2_MAX_GB); served from this server instead")
            return None
        url = publisher.put_file(path, key, MEDIA_TYPES[row["fmt"]], f"quotegifr-{rid[:8]}.{row['fmt']}")
    except PublishUnreachable as e:
        log.warning("publishing %s failed: %s", rid, e)
        with conn:
            conn.execute("UPDATE renders SET publish_error = ? WHERE id = ?", (str(e)[:300], rid))
        raise
    except PublishError as e:
        log.warning("publishing %s failed: %s", rid, e)
        _fail(conn, rid, str(e)[:300])
        return None
    with conn:
        conn.execute("UPDATE renders SET published_url = ?, published_at = CURRENT_TIMESTAMP, publish_error = NULL,"
                     " publish_attempts = publish_attempts + 1, r2_evicted_at = NULL WHERE id = ?", (url, rid))
    log.info("published %s (%d KB)", rid, size // 1024)
    return url


def make_room(conn, settings, publisher: R2Publisher, size: int, keep: str | None = None) -> bool:
    """Free R2 space for `size` more bytes by evicting the published clips accessed longest ago
    (never-accessed clips count from when they were made).

    Evicted clips keep their row (the recipe), so opening one again re-renders and re-publishes it.
    Returns False if `size` alone is over the cap.
    """
    cap = settings.r2_max_gb * 1e9
    if size > cap:
        return False
    used = usage(conn)["bytes"]
    if used + size <= cap:
        return True
    victims = conn.execute(
        "SELECT id, bytes, json_extract(recipe_json, '$.fmt') AS fmt FROM renders"
        " WHERE published_url IS NOT NULL AND id IS NOT ?"
        " ORDER BY COALESCE(last_hit_at, created_at), created_at", (keep,))
    for v in victims.fetchall():
        if used + size <= cap:
            break
        evict(conn, publisher, v["id"], v["fmt"])
        used -= v["bytes"] or 0
    return used + size <= cap


def evict(conn, publisher: R2Publisher, rid: str, fmt: str) -> None:
    """Take a clip off R2 to make room, keeping its recipe so it can be made again on demand."""
    publisher.delete(R2Publisher.key_for(rid, fmt))
    with conn:
        conn.execute("UPDATE renders SET published_url = NULL, published_at = NULL, publish_error = NULL,"
                     " publish_attempts = 0, r2_evicted_at = CURRENT_TIMESTAMP WHERE id = ?", (rid,))
    log.info("evicted %s from R2 to make room (re-made when opened again)", rid)


def record_hit(conn, rid: str) -> bool:
    """Count one access of a clip's file. Returns False if there's no such clip."""
    with conn:
        n = conn.execute("UPDATE renders SET hit_count = hit_count + 1, last_hit_at = CURRENT_TIMESTAMP"
                         " WHERE id = ?", (rid,)).rowcount
        if n:
            conn.execute("INSERT INTO render_hits (render_id, day, hits) VALUES (?, date('now'), 1)"
                         " ON CONFLICT (render_id, day) DO UPDATE SET hits = hits + 1", (rid,))
    return bool(n)


def _fail(conn, rid: str, error: str) -> None:
    with conn:
        conn.execute("UPDATE renders SET publish_error = ?, publish_attempts = publish_attempts + 1 WHERE id = ?",
                     (error, rid))


def retry_pending(conn, settings, publisher: R2Publisher, limit: int = 10) -> int:
    """Publish finished renders that aren't on R2 yet (earlier failures, or made before R2 was set up)
    while their cached file still exists. Returns how many were published."""
    rows = conn.execute(
        "SELECT id, json_extract(recipe_json, '$.fmt') AS fmt FROM renders"
        " WHERE status = 'done' AND published_url IS NULL AND r2_evicted_at IS NULL AND publish_attempts < ?"
        " ORDER BY created_at DESC LIMIT 200", (MAX_ATTEMPTS,)).fetchall()
    done = 0
    for r in rows:
        if done >= limit:
            break
        if (settings.renders_dir / f"{r['id']}.{r['fmt']}").exists():
            try:
                url = publish_render(conn, settings, publisher, r["id"])
            except PublishUnreachable:
                break  # try again next pass
            if url:
                done += 1
    return done


def delete_render(conn, settings, publisher: R2Publisher | None, rid: str) -> bool:
    """Remove a clip everywhere: R2 object, cached file and the database row."""
    row = conn.execute("SELECT published_url, json_extract(recipe_json, '$.fmt') AS fmt FROM renders WHERE id = ?",
                       (rid,)).fetchone()
    if row is None:
        return False
    if row["published_url"]:
        if publisher is None:
            raise PublishError("R2 is not configured, so the published copy can't be deleted")
        publisher.delete(R2Publisher.key_for(rid, row["fmt"]))
    (settings.renders_dir / f"{rid}.{row['fmt']}").unlink(missing_ok=True)
    with conn:
        conn.execute("DELETE FROM renders WHERE id = ?", (rid,))
    return True
