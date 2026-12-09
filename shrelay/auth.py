"""Cloudflare Access JWT decoding, verification and source helpers."""
from __future__ import annotations

import base64
import json
import socket
import threading
from typing import Any, Optional

import jwt
from jwt import PyJWKClient


_HOSTNAME_CACHE: dict[str, Optional[str]] = {}
_HOSTNAME_PENDING: set[str] = set()
_HOSTNAME_LOCK = threading.Lock()
# Upper bound on cached reverse-DNS results. The oldest entries
# are evicted first, so a long-running daemon does not accumulate
# cache entries without bound.
_HOSTNAME_CACHE_LIMIT = 1024


def reverse_hostname(ip: Optional[str]) -> Optional[str]:
    """Best-effort reverse DNS for display. Resolves in a background thread
    and caches the result; returns None while unresolved or on failure."""
    if not ip:
        return None
    with _HOSTNAME_LOCK:
        if ip in _HOSTNAME_CACHE:
            return _HOSTNAME_CACHE[ip]
        if ip in _HOSTNAME_PENDING:
            return None
        _HOSTNAME_PENDING.add(ip)

    def _resolve() -> None:
        name: Optional[str] = None
        try:
            name = socket.gethostbyaddr(ip)[0]
        except (OSError, UnicodeError):
            name = None
        with _HOSTNAME_LOCK:
            if ip not in _HOSTNAME_CACHE:
                while len(_HOSTNAME_CACHE) >= _HOSTNAME_CACHE_LIMIT:
                    del _HOSTNAME_CACHE[next(iter(_HOSTNAME_CACHE))]
            _HOSTNAME_CACHE[ip] = name
            _HOSTNAME_PENDING.discard(ip)

    threading.Thread(target=_resolve, daemon=True, name="shrelay-rdns").start()
    return None


def decode_access_jwt_claims(header_value: Optional[str]) -> dict[str, Any]:
    """Decode the payload of a Cf-Access-Jwt-Assertion JWT for display only.

    The signature is NOT verified. The result must never be used for
    authorization; Cloudflare Access and the Bearer check are the
    authorization layers.
    """
    if not header_value:
        return {}
    parts = header_value.split(".")
    if len(parts) != 3:
        return {}
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (ValueError, UnicodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


# --- Access JWT verification -------------------------------------------


class AccessJwtError(ValueError):
    """An Access JWT is missing, malformed or fails verification."""


def normalize_team_domain(raw: str) -> str:
    """Normalize a Cloudflare One team domain to an https issuer URL.

    Accepts a bare host (``japanerd.cloudflareaccess.com``) or a full
    URL, and strips any trailing slash.
    """
    value = raw.strip().rstrip("/")
    if value and "://" not in value:
        value = "https://" + value
    return value


def verify_access_jwt(
    token: Optional[str],
    *,
    team_domain: str,
    audience: str,
    jwk_client: Optional[PyJWKClient] = None,
    signing_key: Any = None,
) -> dict[str, Any]:
    """Verify a Cf-Access-Jwt-Assertion JWT and return its claims.

    The signature is checked with the signing key whose ``kid`` matches
    the token header, taken from the team domain's certs endpoint
    unless a key or client is supplied. The algorithm is pinned to
    RS256, and ``iss``, ``aud`` and ``exp`` are required and checked
    (with 60 seconds of clock-skew leeway). Raises AccessJwtError on
    any failure; the returned claims are the only ones a caller may
    use for authorization.
    """
    if not token:
        raise AccessJwtError("missing Access JWT")
    try:
        if signing_key is not None:
            key = signing_key
        else:
            client = jwk_client or PyJWKClient(
                team_domain + "/cdn-cgi/access/certs"
            )
            key = client.get_signing_key_from_jwt(token).key
        claims = jwt.decode(
            token,
            key=key,
            algorithms=["RS256"],
            audience=audience,
            issuer=team_domain,
            leeway=60,
            options={"require": ["exp", "iss", "aud"]},
        )
    except jwt.exceptions.InvalidTokenError as exc:
        raise AccessJwtError(str(exc)) from exc
    except AccessJwtError:
        raise
    except Exception as exc:
        raise AccessJwtError(
            f"failed to obtain Access signing key: {exc}"
        ) from exc
    if not isinstance(claims, dict):
        raise AccessJwtError("Access JWT payload is not an object")
    return claims


class AccessJwtVerifier:
    """Stateful Access JWT verifier with a cached JWKS client.

    One instance is created per daemon when both the team domain and
    the audience are configured. PyJWKClient fetches the certs
    endpoint lazily, caches the keys, and refetches when an unknown
    ``kid`` appears, so signing-key rotation needs no restart.
    """

    def __init__(self, team_domain: str, audience: str) -> None:
        self.team_domain = normalize_team_domain(team_domain)
        self.audience = audience
        self._jwk_client = PyJWKClient(
            self.team_domain + "/cdn-cgi/access/certs"
        )

    def verify(self, token: Optional[str]) -> dict[str, Any]:
        return verify_access_jwt(
            token,
            team_domain=self.team_domain,
            audience=self.audience,
            jwk_client=self._jwk_client,
        )
