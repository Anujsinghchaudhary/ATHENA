"""A stand-in for Google's signing keys: a JWKS endpoint on the host plus a signer for ID tokens.

Bound to 127.0.0.1; the API container reaches it at http://host.docker.internal:<port>/certs, like FakeProvider.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from joserfc import jwt
from joserfc.jwk import RSAKey

CLIENT_ID = "athena-tests.apps.googleusercontent.com"


class FakeGoogle:
    def __init__(self) -> None:
        self.key = RSAKey.generate_key(2048, parameters={"kid": "fake-google-1", "alg": "RS256", "use": "sig"})
        document = json.dumps({"keys": [self.key.as_dict(private=False)]}).encode()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return None

            def do_GET(self) -> None:  # noqa: N802 - http.server's method name
                status = 200 if self.path == "/certs" else 404
                body = document if status == 200 else b"{}"
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "public, max-age=3600")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def jwks_url(self) -> str:
        return f"http://host.docker.internal:{self.server.server_address[1]}/certs"

    def __enter__(self) -> FakeGoogle:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()

    def sign(self, key: RSAKey | None = None, **overrides: Any) -> str:
        """An ID token like Google's; ``overrides`` replace claims (None removes one)."""
        now = int(time.time())
        claims = {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "sub": "1000001", "iat": now,
                  "exp": now + 600, "email": "visitor@example.com", "email_verified": True, "name": "Test Visitor"}
        claims.update(overrides)
        signer = key or self.key
        return jwt.encode({"alg": "RS256", "kid": signer.kid}, {k: v for k, v in claims.items() if v is not None},
                          signer)
