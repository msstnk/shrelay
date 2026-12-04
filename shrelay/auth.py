"""Cloudflare Access JWT decoding and source display helpers."""
from __future__ import annotations

import base64
import json
import socket
import threading
from typing import Any, Optional


_HOSTNAME_CACHE: dict[str, Optional[str]] = {}
_HOSTNAME_PENDING: set[str] = set()
_HOSTNAME_LOCK = threading.Lock()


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
