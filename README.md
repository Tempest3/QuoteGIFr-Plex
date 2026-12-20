# QuoteGIFr for Plex

Search the subtitles of every movie and TV episode in your Plex library, pick a quote
(plus a few lines either side), and turn it into a short GIF, MP4 or WebP with burned-in captions.
A self-hosted rewrite of the 2019 [QuoteGIFr](https://github.com/Acera-chan/QuoteGIFr) class project.

> **Status:** in use: self-hosted on Unraid and open to the Plex server's users since December 2026.
> Features: renderer, Plex sync + subtitle index, scoped search, clip editor, Plex sign-in with owner
> approval and per-user limits (each user sees only what the server shares with them), Cloudflare R2
> publishing with view counts. Planned: editor polish.

## How it works

- **Plex is the catalog.** Items are identified by Plex rating key; file paths come from Plex and
  are mapped into the container's read-only media mount (`PATH_MAP`).
- **Subtitles are indexed** into SQLite FTS5. Sidecar `.srt` files (e.g. from Bazarr) are preferred;
  embedded text tracks are extracted once and cached.
- **Renders are recipes.** Each GIF is stored as its parameters; the file itself is a size-capped
  cache that can be regenerated, and can be published to Cloudflare R2 for long-term links.
- **Clips are capped** at `MAX_CLIP_MS` (default 10 s), enforced server-side.

## Access

Users sign in with Plex (PIN flow on plex.tv; QuoteGIFr never sees passwords and doesn't keep
user tokens). The account must own or have been shared this Plex server, and then waits for an
admin to approve it at `/admin`. The server owner is approved and made admin automatically.

Each user only sees what the Plex server shares with them: at sign-in, QuoteGIFr lists the
libraries with that user's own server token, so Plex applies library shares and label
restrictions itself. A whole shared library is remembered as such (titles added later appear);
otherwise the visible shows and movies are. Admins see everything. `/admin` shows what each user
can see. Limited users are asked to sign in again after `ACCESS_MAX_AGE_DAYS`, so changed or
revoked shares take effect. Granting a single season or episode shows the whole show.
Shared result pages (`/r/<id>`) and their files are public so they can be pasted into chats.

## Storage

| Mount | Purpose | Suggested Unraid path |
|---|---|---|
| `/config` | Database, extracted subtitles, session key | `/mnt/user/appdata/quotegifr` |
| `/cache` | Rendered GIFs and thumbnails (capped by `RENDER_CACHE_MAX_MB` / `THUMB_CACHE_MAX_MB`) | Cache-pool-only share, mover off, e.g. `/mnt/cache/quotegifr-cache` |
| `/media` | Your media, **read-only** | Same share Plex uses |
| `/tmp/quotegifr` | ffmpeg scratch | tmpfs (RAM) |

## Configuration

| Variable | Default | |
|---|---|---|
| `PLEX_URL` | | e.g. `http://plex:32400` |
| `PLEX_TOKEN` | | Server owner's token |
| `PATH_MAP` | | `plexprefix:containerprefix`, `;`-separated, e.g. `/data:/media` |
| `PUBLIC_URL` | `http://localhost:8080` | External URL; `https://` enables secure cookies |
| `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET` | empty | Cloudflare R2 bucket and an API token scoped to it (Object Read & Write). All set = finished clips are uploaded |
| `R2_PUBLIC_BASE_URL` | empty | Custom domain on the bucket, e.g. `https://gifs.example.com`; share links point here |
| `R2_MAX_GB` | `9` | R2 storage cap (free tier is 10 GB). When full, the clips accessed longest ago (or, if never accessed, made longest ago) are removed from R2; opening one again re-renders and re-publishes it |
| `HIT_KEY` | empty | Shared secret for view counts sent by the Worker in `cloudflare/` in front of the bucket. Empty = the hit endpoint is off |
| `SESSION_SECRET` | random, saved in `/config` | |
| `REQUIRE_SERVER_ACCESS` | `true` | Only Plex accounts that own or were shared the server may request access |
| `ACCESS_MAX_AGE_DAYS` | `7` | Limited (non-admin) users sign in again after this, to pick up changes to their Plex share |
| `RENDER_RATE_PER_HOUR` | `30` | Clips per user per hour (admins exempt) |
| `INTERACTIVE_RATE_PER_MIN` | `90` | Frame grabs + quick previews per user per minute |
| `DEV_AUTH_BYPASS` | `false` | Skip sign-in entirely. Local development only |
| `MAX_CLIP_MS` | `10000` | |
| `RENDER_CONCURRENCY` | `1` | Simultaneous ffmpeg renders |
| `RENDER_CACHE_MAX_MB` / `RENDER_CACHE_TTL_HOURS` | `2048` / `48` | |
| `THUMB_CACHE_MAX_MB` | `256` | |
| `HWACCEL` | `auto` | `auto` / `vaapi` / `none`. GPU decode + scale via `/dev/dri` (Intel Arc etc.), software fallback |
| `VAAPI_DEVICE` | `/dev/dri/renderD128` | |
| `FFMPEG_THREADS` | `4` | CPU threads per render |
| `SUB_LANGS` | `en` | Preference order (ISO 639-1 or 639-2) |
| `SYNC_INTERVAL_MIN` | `30` | Plex library sync interval; `0` disables |
| `INDEX_WINDOW` | `02:00-06:00` | When embedded subtitle tracks may be extracted (reads whole files) |
| `PUID` / `PGID` | `99` / `100` | |

Pass the GPU with `--device /dev/dri` (the Unraid template does). On a low-power CPU this
matters: a 10 s GIF from a 4K HDR source costs ~0.8 CPU-seconds with GPU decoding versus ~9 in
software (and ~69 with a naive filter order).

An Unraid template is in [`unraid/quotegifr.xml`](unraid/quotegifr.xml).

## Known limitations

- **Dolby Vision profile 5** (common in streaming WEB-DLs labelled just "DV", with no HDR10) is
  not supported: these files have no HDR10 base layer, and clips come out with a green or purple
  tint. The editor warns when a title is one of these. HDR10, HDR10+, HLG and Dolby Vision
  profiles 7 and 8 (which carry an HDR10 base layer) are tone-mapped correctly. Supporting
  profile 5 would mean ffmpeg's `libplacebo` filter with Vulkan; it isn't planned for now.

## Command line

Inside the container (`docker exec -it quotegifr quotegifr ...`) or a dev venv:

```bash
quotegifr sync              # mirror Plex + index new/changed sidecar subtitles (also runs every SYNC_INTERVAL_MIN)
quotegifr sync --full       # re-fetch metadata for every item
quotegifr extract --key N   # extract an embedded subtitle track now (reads the whole file)
quotegifr search '"this is the way"'
quotegifr stats
```

Subtitle choice per item: languages in `SUB_LANGS` order; sidecar tracks (served by Plex, e.g. from
Bazarr) before embedded; regular before SDH; forced/signs/commentary never. Image-based tracks
(PGS/VobSub) and closed captions (EIA-608) are not indexed.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q                       # needs ffmpeg on PATH
CONFIG_DIR=./config .venv/bin/uvicorn --factory quotegifr.main:app --reload
```

To run the real image locally against your media (host ffmpeg builds often lack HEVC):

```bash
podman build -t quotegifr-plex:dev .
MEDIA_DIR=/path/plex/sees/as/data scripts/dev-container.sh   # reads PLEX_URL/PLEX_TOKEN from .env
```

The caption font is [Anton](https://github.com/googlefonts/AntonFont) (SIL Open Font License, see
`src/quotegifr/fonts/OFL.txt`).
