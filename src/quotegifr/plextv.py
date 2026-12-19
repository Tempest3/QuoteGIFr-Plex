"""plex.tv account API: user identity and which servers a user can reach.

(The PIN sign-in itself runs in the user's browser, see static/app.js.)"""

from __future__ import annotations

import httpx

from . import __version__

PLEX_TV = "https://plex.tv"


class PlexTV:
    def __init__(self, client_id: str, product: str = "QuoteGIFr", http: httpx.Client | None = None,
                 device_name: str = "QuoteGIFr"):
        self.client_id = client_id
        self.product = product
        self.http = http or httpx.Client(base_url=PLEX_TV, timeout=15)
        self.headers = {
            "Accept": "application/json",
            "X-Plex-Product": product,
            "X-Plex-Version": __version__,
            "X-Plex-Client-Identifier": client_id,
            "X-Plex-Device": "QuoteGIFr",
            "X-Plex-Device-Name": device_name,
            "X-Plex-Platform": "QuoteGIFr server",
        }

    def _get(self, path: str, token: str | None = None, **params) -> dict | list:
        h = dict(self.headers)
        if token:
            h["X-Plex-Token"] = token
        r = self.http.get(path, params=params, headers=h)
        r.raise_for_status()
        return r.json()

    def user(self, token: str) -> dict:
        d = self._get("/api/v2/user", token)
        return {"id": int(d["id"]), "username": d.get("username") or d.get("title") or "plex user",
                "thumb": d.get("thumb")}

    def server_token(self, token: str, machine_id: str) -> str | None:
        """The account's own access token for the server with this machineIdentifier, or None if
        the server isn't shared with them. Requests made with it see only what they were shared."""
        resources = self._get("/api/v2/resources", token, includeHttps=1, includeRelay=0)
        for r in resources:
            if r.get("clientIdentifier") == machine_id and "server" in (r.get("provides") or ""):
                return r.get("accessToken") or None
        return None

    def granted_items(self, owner_token: str, machine_id: str) -> dict[int, list[dict]]:
        """Titles given to people one by one with Plex's "Grant access" (not whole libraries),
        per plex.tv user id: [{"type": "show"|"movie"|..., "key": rating key, "title": ...}].
        Needs the server owner's token. Only accepted shares of this server are included."""
        out: dict[int, list[dict]] = {}
        for src in self._get("/api/v2/shared_sources/owned", owner_token):
            if src.get("status") != "accepted" or src.get("origin") != f"server://{machine_id}":
                continue
            items = out.setdefault(int(src["invited"]["id"]), [])
            for it in src.get("sharedItems") or []:
                uri = it.get("uri") or ""
                if it.get("status") != "accepted" or "/library/metadata/" not in uri:
                    continue
                try:
                    key = int(uri.rsplit("/library/metadata/", 1)[1].split("/")[0])
                except ValueError:
                    continue
                items.append({"type": it.get("type"), "key": key, "title": it.get("title") or ""})
        return out
