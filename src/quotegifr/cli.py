"""Command line: `quotegifr sync|index|extract|search|stats` (also `docker exec <c> quotegifr ...`)."""

from __future__ import annotations

import argparse
import json
import logging
import sys

from . import db, index, indexer
from .config import Settings
from .plex import PlexClient


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="quotegifr")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("sync", help="mirror Plex libraries, then index sidecar subtitles")
    p.add_argument("--full", action="store_true", help="re-fetch metadata for every item")
    p.add_argument("--section", type=int, action="append", help="only this library section id (repeatable)")
    p.add_argument("--no-index", action="store_true", help="only sync metadata")
    p.add_argument("--limit", type=int, help="index at most N items")
    p.add_argument("--tracks", action="store_true",
                   help="also compare every title's subtitle tracks with Plex (as the nightly check does)")

    p = sub.add_parser("index", help="index pending sidecar subtitles via Plex")
    p.add_argument("--limit", type=int)
    p.add_argument("--key", type=int, action="append",
                   help="read this title (rating key) from Plex and download its subtitles again, e.g. after "
                        "replacing the file under the same name (repeatable)")

    p = sub.add_parser("extract", help="extract and index embedded subtitle tracks (reads whole files)")
    p.add_argument("--limit", type=int)
    p.add_argument("--key", type=int, action="append", help="only this rating key (repeatable)")
    p.add_argument("--ignore-window", action="store_true", help=f"run outside INDEX_WINDOW")

    p = sub.add_parser("search", help="search the subtitle index")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=10)

    sub.add_parser("stats", help="index statistics")

    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings()
    settings.ensure_dirs()
    conn = db.connect(settings.db_path)
    db.migrate(conn)
    say = lambda msg: print(msg, flush=True)  # noqa: E731

    if args.cmd in ("sync", "index"):
        plex = PlexClient(settings.plex_url, settings.plex_token.get_secret_value(), settings.plex_timeout_s)
        if args.cmd == "sync":
            st = indexer.sync_library(conn, plex, settings, full=args.full, sections=args.section, progress=say)
            say(f"sync: {st}")
            if args.tracks:
                say(f"subtitle tracks: {indexer.check_subtitle_tracks(conn, plex, settings)} titles changed")
            if args.no_index:
                return 0
        if args.cmd == "index" and args.key:
            st = indexer.reread_subtitles(conn, plex, settings, args.key)
        else:
            st = indexer.index_pending_plex(conn, plex, settings, limit=args.limit, progress=say)
        say(f"index: indexed={st.indexed} failed={st.failed} lines={st.lines} in {st.seconds:.0f}s")
        for e in st.errors:
            say(f"  ! {e}")
    elif args.cmd == "extract":
        if not args.key and not args.ignore_window and not indexer.in_window(settings.index_window):
            say(f"outside INDEX_WINDOW ({settings.index_window}); use --ignore-window or --key")
            return 1
        st = indexer.extract_embedded(conn, settings, limit=args.limit, rating_keys=args.key, progress=say)
        say(f"extract: indexed={st.indexed} failed={st.failed} lines={st.lines} in {st.seconds:.0f}s")
    elif args.cmd == "search":
        for h in index.search(conn, args.query, limit=args.limit):
            say(f"{h.label}  [{h.start_ms / 1000:.1f}s]  {h.text.replace(chr(10), ' / ')}")
    elif args.cmd == "stats":
        say(json.dumps(indexer.library_stats(conn), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
