"""plex.tv account API: PIN sign-in, user identity, and which servers a user can reach."""

from __future__ import annotations

from urllib.parse import urlencode

import httpx

from . import __version__

PLEX_TV = "https://plex.tv"
PLEX_AUTH_APP = "https://app.plex.tv/auth#?"


class PlexTV:
    def __init__(self, client_id: str, product: str = "QuoteGIFr", http: httpx.Client | None = None):
        self.client_id = client_id
        self.product = product
        self.http = http or httpx.Client(base_url=PLEX_TV, timeout=15)
        self.headers = {
            "Accept": "application/json",
            "X-Plex-Product": product,
            "X-Plex-Version": __version__,
            "X-Plex-Client-Identifier": client_id,
        }

    def _get(self, path: str, token: str | None = None, **params) -> dict | list:
        h = dict(self.headers)
        if token:
            h["X-Plex-Token"] = token
        r = self.http.get(path, params=params, headers=h)
        r.raise_for_status()
        return r.json()

    def create_pin(self) -> dict:
        """Returns {'id': ..., 'code': ...}."""
        r = self.http.post("/api/v2/pins", params={"strong": "true"}, headers=self.headers)
        r.raise_for_status()
        data = r.json()
        return {"id": int(data["id"]), "code": data["code"]}

    def auth_url(self, code: str, forward_url: str) -> str:
        return PLEX_AUTH_APP + urlencode({
            "clientID": self.client_id,
            "code": code,
            "forwardUrl": forward_url,
            "context[device][product]": self.product,
        })

    def check_pin(self, pin_id: int) -> str | None:
        """The user's auth token once they have approved the PIN, else None."""
        data = self._get(f"/api/v2/pins/{int(pin_id)}")
        return data.get("authToken") or None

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
