"""Google ID token verification with locally generated keys and an injected key fetcher (no network)."""

from __future__ import annotations

import base64
import json
import time

import pytest
from joserfc import jwt
from joserfc.jwk import OctKey, RSAKey

from athena.auth.google import GoogleUnavailable, GoogleVerifier, InvalidIdToken

CLIENT_ID = "client-123.apps.googleusercontent.com"


def rsa_key(kid: str) -> RSAKey:
    return RSAKey.generate_key(2048, parameters={"kid": kid, "alg": "RS256", "use": "sig"})


class Clock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


class Jwks:
    """Serves a key set and counts fetches."""

    def __init__(self, *keys: RSAKey, max_age: int | None = 3600) -> None:
        self.keys = list(keys)
        self.max_age = max_age
        self.calls = 0
        self.fail = False

    def __call__(self, url: str, timeout_s: float):
        self.calls += 1
        if self.fail:
            raise OSError("network down")
        return {"keys": [key.as_dict(private=False) for key in self.keys]}, self.max_age


def claims(**overrides):
    now = int(time.time())
    base = {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "sub": "1084", "iat": now, "exp": now + 600,
            "email": "Ada@Example.com", "email_verified": True, "name": "Ada Lovelace"}
    base.update(overrides)
    return {k: v for k, v in base.items() if v is not None}


def sign(key: RSAKey, payload: dict) -> str:
    return jwt.encode({"alg": "RS256", "kid": key.kid}, payload, key)


def verifier(fetch: Jwks, clock: Clock | None = None) -> GoogleVerifier:
    return GoogleVerifier(CLIENT_ID, "https://keys.invalid/certs", fetch=fetch, clock=clock or Clock())


def test_a_valid_token_yields_the_identity():
    key = rsa_key("k1")
    identity = verifier(Jwks(key)).verify(sign(key, claims()))
    assert identity.sub == "1084"
    assert identity.email == "Ada@Example.com"
    assert identity.email_verified is True
    assert identity.name == "Ada Lovelace"


def test_email_verified_as_string_is_accepted():
    key = rsa_key("k1")
    assert verifier(Jwks(key)).verify(sign(key, claims(email_verified="true"))).email_verified is True
    assert verifier(Jwks(key)).verify(sign(key, claims(email_verified=False))).email_verified is False


def test_issuer_without_scheme_is_accepted():
    key = rsa_key("k1")
    assert verifier(Jwks(key)).verify(sign(key, claims(iss="accounts.google.com"))).sub == "1084"


def test_expired_token_is_refused_as_expired():
    key = rsa_key("k1")
    now = int(time.time())
    with pytest.raises(InvalidIdToken) as caught:
        verifier(Jwks(key)).verify(sign(key, claims(iat=now - 7200, exp=now - 3600)))
    assert caught.value.reason == "expired"


@pytest.mark.parametrize("change", [{"aud": "someone-else"}, {"iss": "https://evil.example"}, {"sub": None}])
def test_wrong_claims_are_refused(change):
    key = rsa_key("k1")
    with pytest.raises(InvalidIdToken) as caught:
        verifier(Jwks(key)).verify(sign(key, claims(**change)))
    assert caught.value.reason == "invalid"


def test_a_signature_from_another_key_with_the_same_kid_is_refused():
    published, forger = rsa_key("k1"), rsa_key("k1")
    with pytest.raises(InvalidIdToken):
        verifier(Jwks(published)).verify(sign(forger, claims()))


def test_hs256_and_garbage_are_refused():
    key = rsa_key("k1")
    secret = OctKey.generate_key(256, parameters={"kid": "k1"})
    hs = jwt.encode({"alg": "HS256", "kid": "k1"}, claims(), secret)
    check = verifier(Jwks(key))
    for token in (hs, "garbage", "a.b.c", ""):
        with pytest.raises(InvalidIdToken):
            check.verify(token)


def test_alg_none_is_refused():
    key = rsa_key("k1")

    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    unsigned = f"{part({'alg': 'none', 'kid': 'k1'})}.{part(claims())}."
    with pytest.raises(InvalidIdToken):
        verifier(Jwks(key)).verify(unsigned)


def test_oversized_tokens_are_refused_without_fetching_keys():
    fetch = Jwks(rsa_key("k1"))
    with pytest.raises(InvalidIdToken):
        verifier(fetch).verify("x" * 9000)
    assert fetch.calls == 0


def test_an_unknown_kid_refetches_once_and_accepts_a_rotated_key():
    old, new = rsa_key("old"), rsa_key("new")
    fetch = Jwks(old)
    check = verifier(fetch)
    check.verify(sign(old, claims()))
    assert fetch.calls == 1
    fetch.keys = [old, new]
    assert check.verify(sign(new, claims())).sub == "1084"
    assert fetch.calls == 2


def test_a_second_unknown_kid_within_a_minute_does_not_refetch():
    old, new, other = rsa_key("old"), rsa_key("new"), rsa_key("other")
    fetch = Jwks(old)
    clock = Clock()
    check = verifier(fetch, clock)
    check.verify(sign(old, claims()))
    fetch.keys = [old, new]
    check.verify(sign(new, claims()))
    clock.now += 10
    with pytest.raises(InvalidIdToken):
        check.verify(sign(other, claims()))
    assert fetch.calls == 2


def test_keys_are_cached_for_max_age():
    key = rsa_key("k1")
    fetch = Jwks(key, max_age=100)
    clock = Clock()
    check = verifier(fetch, clock)
    check.verify(sign(key, claims()))
    check.verify(sign(key, claims()))
    assert fetch.calls == 1
    clock.now += 101
    check.verify(sign(key, claims()))
    assert fetch.calls == 2


def test_a_fetch_failure_is_reported_as_unavailable():
    fetch = Jwks(rsa_key("k1"))
    fetch.fail = True
    with pytest.raises(GoogleUnavailable):
        verifier(fetch).verify(sign(rsa_key("k1"), claims()))


def test_streamlit_login_dependencies_are_installed():
    from streamlit.auth_util import is_authlib_installed

    assert is_authlib_installed()
    import authlib.integrations.starlette_client  # noqa: F401
