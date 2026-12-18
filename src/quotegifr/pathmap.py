"""Translate file paths as Plex reports them into paths inside this container.

Clients never send paths; only Plex rating keys. Paths come from Plex and are
still checked to stay inside a mapped (read-only) media root.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import PurePosixPath


class UnmappedPathError(ValueError):
    pass


@dataclass(frozen=True)
class PathMap:
    rules: tuple[tuple[str, str], ...] = ()

    @classmethod
    def parse(cls, spec: str) -> "PathMap":
        rules = []
        for part in spec.split(","):
            part = part.strip()
            if not part:
                continue
            src, sep, dst = part.partition(":")
            if not sep or not src.startswith("/") or not dst.startswith("/"):
                raise ValueError(f"PATH_MAP entry must look like /plex/prefix:/container/prefix, got {part!r}")
            rules.append((_norm(src), _norm(dst)))
        # longest source prefix wins
        rules.sort(key=lambda r: len(r[0]), reverse=True)
        return cls(tuple(rules))

    def to_local(self, plex_path: str) -> str:
        p = _norm(plex_path)
        if not self.rules:
            return p
        for src, dst in self.rules:
            if p == src or p.startswith(src + "/"):
                local = _norm(dst + p[len(src):])
                if local != dst and not local.startswith(dst + "/"):
                    raise UnmappedPathError(plex_path)
                return local
        raise UnmappedPathError(f"{plex_path} is not under any PATH_MAP prefix")


def _norm(p: str) -> str:
    out = os.path.normpath(str(PurePosixPath(p)))
    return "/" + out.lstrip("/")
