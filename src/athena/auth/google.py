"""Verify Google ID tokens against Google's published keys (JWKS).

The console signs people in with Streamlit's ``st.login()`` and sends the Google ID token to ``POST /auth/google``
once; the API checks it here and issues its own session. Only RS256 is accepted; ``iss`` must be Google, ``aud``
the configured client ID, and ``exp``/``iat`` are checked with 60 seconds of leeway. Tokens are never logged.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx2
from joserfc import errors, jwt
from joserfc.jwk import KeySet

log = logging.getLogger(__name__)

GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
MAX_TOKEN_CHARS = 8192
LEEWAY_S = 60
DEFAULT_MAX_AGE_S = 3600
REFETCH_INTERVAL_S = 60

# fetch(url, timeout_s) -> (JWKS document, Cache-Control max-age in seconds or None)
Fetch = Callable[[str, float], tuple[dict[str, Any], int | None]]


@dataclass(frozen=True)
class GoogleIdentity:
    sub: str
    email: str | None
    email_verified: bool
    name: str


class InvalidIdToken(Exception):
    """The ID token is malformed, forged, expired or meant for another client."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class GoogleUnavailable(Exception):
    """Google's keys could not be fetched."""


_MAX_AGE = re.compile(r"max-age=(\d+)")


def http_fetch(url: str, timeout_s: float) -> tuple[dict[str, Any], int | None]:
    response = httpx2.get(url, timeout=timeout_s, follow_redirects=False)
    response.raise_for_status()
    match = _MAX_AGE.search(response.headers.get("cache-control", ""))
    return response.json(), int(match.group(1)) if match else None


class GoogleVerifier:
    def __init__(self, client_id: str, jwks_url: str, *, fetch: Fetch | None = None,
                 clock: Callable[[], float] = time.time, timeout_s: float = 10) -> None:
        self.client_id = client_id
        self.jwks_url = jwks_url
        self._fetch = fetch or http_fetch
        self._clock = clock
        self._timeout_s = timeout_s
        self._lock = threading.Lock()
        self._keys: KeySet | None = None
        self._expires = 0.0
        self._refreshed_at = float("-inf")
        self._claims = jwt.JWTClaimsRegistry(
            leeway=LEEWAY_S,
            iss={"essential": True, "values": list(GOOGLE_ISSUERS)},
            aud={"essential": True, "value": client_id},
            sub={"essential": True},
            exp={"essential": True},
            iat={"essential": True},
        )

    def _load(self) -> KeySet:
        try:
            document, max_age = self._fetch(self.jwks_url, self._timeout_s)
            keys = KeySet.import_key_set(document)
        except Exception as exc:  # noqa: BLE001 - network, HTTP status or a malformed key set
            log.warning("could not fetch Google's signing keys: %s", type(exc).__name__)
            raise GoogleUnavailable("could not fetch Google's signing keys") from exc
        now = self._clock()
        self._keys = keys
        self._expires = now + (max_age if max_age is not None else DEFAULT_MAX_AGE_S)
        return keys

    def _key_set(self, *, refresh: bool = False) -> KeySet | None:
        """The cached keys; reloads when they expired, or on ``refresh`` (unknown kid) at most once a minute."""
        with self._lock:
            now = self._clock()
            if self._keys is None or now >= self._expires:
                return self._load()
            if refresh:
                if now - self._refreshed_at < REFETCH_INTERVAL_S:
                    return None
                self._refreshed_at = now
                return self._load()
            return self._keys

    def _decode(self, id_token: str, keys: KeySet) -> jwt.Token:
        return jwt.decode(id_token, keys, algorithms=["RS256"])

    def verify(self, id_token: str) -> GoogleIdentity:
        if not id_token or len(id_token) > MAX_TOKEN_CHARS:
            raise InvalidIdToken("invalid")
        keys = self._key_set()
        try:
            try:
                token = self._decode(id_token, keys)
            except errors.InvalidKeyIdError:
                # Google rotates its keys; a new kid may be newer than our cache.
                fresh = self._key_set(refresh=True)
                if fresh is None:
                    raise
                token = self._decode(id_token, fresh)
            self._claims.validate(token.claims)
        except errors.ExpiredTokenError as exc:
            raise InvalidIdToken("expired") from exc
        except errors.JoseError as exc:
            raise InvalidIdToken("invalid") from exc
        claims = token.claims
        verified = claims.get("email_verified") in (True, "true")
        return GoogleIdentity(sub=str(claims["sub"]), email=claims.get("email"), email_verified=verified,
                              name=str(claims.get("name") or ""))
