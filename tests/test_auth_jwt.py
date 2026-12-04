"""Tests for Access JWT signature verification (shrelay.auth).

Keys are generated locally with cryptography; no network is used.
The verifier is exercised through verify_access_jwt with an explicit
signing key, which is the same decode path AccessJwtVerifier uses
after its JWKS client resolves the key.
"""
import unittest
from datetime import datetime, timedelta, timezone

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from shrelay.auth import (
    AccessJwtError,
    normalize_team_domain,
    verify_access_jwt,
)

TEAM = "https://japanerd.cloudflareaccess.com"
AUD = "00aa95c2b821f94f518e4864e22e405c9d1cdb918815b28efe4912eb936745da"


def _keypair():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return priv, priv.public_key()


PRIV, PUB = _keypair()
OTHER_PRIV, _OTHER_PUB = _keypair()


def _token(priv, **overrides):
    now = datetime.now(timezone.utc)
    claims = {
        "iss": TEAM,
        "aud": AUD,
        "exp": now + timedelta(minutes=10),
        "iat": now,
        "nbf": now,
        "common_name": "abc123.access",
        "type": "app",
    }
    claims.update(overrides)
    return jwt.encode(claims, priv, algorithm="RS256")


def _verify(token, key=PUB):
    return verify_access_jwt(
        token, team_domain=TEAM, audience=AUD, signing_key=key
    )


class TestVerifyAccessJwt(unittest.TestCase):
    def test_valid_token(self):
        claims = _verify(_token(PRIV))
        self.assertEqual(claims["common_name"], "abc123.access")

    def test_wrong_key_rejected(self):
        with self.assertRaises(AccessJwtError):
            _verify(_token(OTHER_PRIV))

    def test_expired_rejected(self):
        now = datetime.now(timezone.utc)
        token = _token(
            PRIV,
            exp=now - timedelta(hours=1),
            iat=now - timedelta(hours=2),
            nbf=now - timedelta(hours=2),
        )
        with self.assertRaises(AccessJwtError):
            _verify(token)

    def test_wrong_audience_rejected(self):
        with self.assertRaises(AccessJwtError):
            _verify(_token(PRIV, aud="0" * 64))

    def test_wrong_issuer_rejected(self):
        with self.assertRaises(AccessJwtError):
            _verify(_token(PRIV, iss="https://evil.cloudflareaccess.com"))

    def test_missing_token_rejected(self):
        with self.assertRaises(AccessJwtError):
            _verify(None)
        with self.assertRaises(AccessJwtError):
            _verify("")

    def test_garbage_token_rejected(self):
        with self.assertRaises(AccessJwtError):
            _verify("not.a.jwt")


class TestNormalizeTeamDomain(unittest.TestCase):
    def test_bare_host_gets_https(self):
        self.assertEqual(
            normalize_team_domain("japanerd.cloudflareaccess.com"), TEAM
        )

    def test_trailing_slash_stripped(self):
        self.assertEqual(normalize_team_domain(TEAM + "/"), TEAM)

    def test_empty_stays_empty(self):
        self.assertEqual(normalize_team_domain(""), "")


if __name__ == "__main__":
    unittest.main()
