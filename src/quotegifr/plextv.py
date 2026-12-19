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
