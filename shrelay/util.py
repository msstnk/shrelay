"""Shared constants and small helpers."""
from __future__ import annotations

import ctypes
import ctypes.util
import ipaddress
import os
import signal
import socket
import sys
import threading
from datetime import datetime
from typing import Any, Optional


PR_SET_NO_NEW_PRIVS = 38
PR_GET_NO_NEW_PRIVS = 39
MAX_REQUEST_BODY_BYTES = 1048576  # 1 MiB
FILE_STREAM_CHUNK_SIZE = 1048576  # 1 MiB
DEFAULT_MAX_FILE_BYTES = 104857600  # 100 MiB
READ_CHUNK_SIZE = 8192
CLEANUP_INTERVAL_SEC = 10.0
DEFAULT_TAIL_LINES = 80
REQUEST_IO_TIMEOUT_SEC = 60.0
FLOOD_THROTTLE_SEC = 0.1
DEFAULT_EXTRA_ALLOWED_DIRS = ["/tmp"]
DUMMY_ACCESS_COMMON_NAME = "YOUR_ACCESS_TOKEN_ID"

ALLOWED_SIGNALS: dict[str, int] = {
    "INT": signal.SIGINT,
    "TERM": signal.SIGTERM,
    "KILL": signal.SIGKILL,
    "HUP": signal.SIGHUP,
}

_LOG_LOCK = threading.Lock()


def log_line(message: str) -> None:
    """Write a single timestamped log line to stderr."""
    ts = datetime.now().astimezone().isoformat(timespec="seconds")
    safe_msg = message.replace("\r", "\\r").replace("\n", "\\n")
    with _LOG_LOCK:
        sys.stderr.write(f"{ts} [shrelay] {safe_msg}\n")
        sys.stderr.flush()


def is_loopback_host(host: str) -> bool:
    """Return True if host refers exclusively to a loopback address."""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        if host.lower() == "localhost":
            return True
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError:
            return False
        if not infos:
            return False
        for info in infos:
            addr = info[4][0]
            # Strip IPv6 scope id if present
            if isinstance(addr, str) and "%" in addr:
                addr = addr.split("%", 1)[0]
            try:
                if not ipaddress.ip_address(addr).is_loopback:
                    return False
            except ValueError:
                return False
        return True


def normalize_ip(addr: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Parse an IP address and unwrap IPv4-mapped IPv6 addresses."""
    if isinstance(addr, str) and "%" in addr:
        addr = addr.split("%", 1)[0]
    ip = ipaddress.ip_address(addr)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def truncate_line_tail_utf8(line: str, max_bytes: int) -> tuple[str, int, int]:
    """Keep only the last max_bytes of line (UTF-8).

    Returns (kept_line, kept_bytes, dropped_bytes).
    """
    raw = line.encode("utf-8")
    total = len(raw)
    if total <= max_bytes:
        return line, total, 0

    tail = raw[-max_bytes:]
    # Skip leading UTF-8 continuation bytes (10xxxxxx) to avoid splitting a codepoint.
    start = 0
    while start < len(tail) and (tail[start] & 0xC0) == 0x80:
        start += 1
    kept_raw = tail[start:]
    kept_str = kept_raw.decode("utf-8", errors="replace")
    kept_bytes = len(kept_str.encode("utf-8"))
    dropped_bytes = total - kept_bytes
    return kept_str, kept_bytes, dropped_bytes


def format_mtime_iso(mtime: float) -> str:
    """Format a POSIX timestamp as timezone-aware ISO 8601."""
    return datetime.fromtimestamp(mtime).astimezone().isoformat()


def enable_no_new_privs() -> None:
    """Set PR_SET_NO_NEW_PRIVS and verify with PR_GET_NO_NEW_PRIVS."""
    libc_name = ctypes.util.find_library("c") or "libc.so.6"
    try:
        libc = ctypes.CDLL(libc_name, use_errno=True)
    except OSError as exc:
        sys.stderr.write(f"error: failed to load libc ({libc_name}): {exc}\n")
        sys.exit(1)

    libc.prctl.argtypes = [
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]
    libc.prctl.restype = ctypes.c_int

    ctypes.set_errno(0)
    ret = libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)
    if ret != 0:
        err = ctypes.get_errno()
        sys.stderr.write(
            f"error: prctl(PR_SET_NO_NEW_PRIVS) failed: {os.strerror(err)} (errno={err})\n"
        )
        sys.exit(1)

    ctypes.set_errno(0)
    val = libc.prctl(PR_GET_NO_NEW_PRIVS, 0, 0, 0, 0)
    if val != 1:
        err = ctypes.get_errno()
        sys.stderr.write(
            f"error: prctl(PR_GET_NO_NEW_PRIVS) returned {val} (expected 1, errno={err})\n"
        )
        sys.exit(1)
