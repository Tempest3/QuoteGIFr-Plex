"""Keeps local caches inside their disk budget (notes §6c)."""

from __future__ import annotations

import logging
import time
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)


@dataclass
class PruneResult:
    removed: int = 0
    freed_bytes: int = 0
    remaining_bytes: int = 0


def touch(path: Path) -> None:
    """Mark a cached file as recently used (LRU is based on mtime)."""
    try:
        path.touch(exist_ok=True)
    except OSError:
        pass


def prune(
    directory: Path,
    max_bytes: int,
    max_age_s: float | None = None,
    evict_first: Collection[str] = (),
    now: float | None = None,
) -> PruneResult:
    """Delete expired files, then least-recently-used ones until under max_bytes.

    Files whose stem is in evict_first (e.g. renders already published to R2)
    are removed before any others.
    """
    now = time.time() if now is None else now
    res = PruneResult()
    files = []
    for p in directory.rglob("*"):
        try:
            if p.is_file():
                st = p.stat()
                files.append((p, st.st_size, st.st_mtime))
        except FileNotFoundError:
            continue

    keep = []
    for p, size, mtime in files:
        if max_age_s is not None and now - mtime > max_age_s:
            _unlink(p, size, res)
        else:
            keep.append((p, size, mtime))

    total = sum(s for _, s, _ in keep)
    keep.sort(key=lambda f: (f[0].stem not in evict_first, f[2]))
    for p, size, _ in keep:
        if total <= max_bytes:
            break
        _unlink(p, size, res)
        total -= size
    res.remaining_bytes = total
    return res


def _unlink(p: Path, size: int, res: PruneResult) -> None:
    try:
        p.unlink()
        res.removed += 1
        res.freed_bytes += size
    except FileNotFoundError:
        pass
