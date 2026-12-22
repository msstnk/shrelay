"""Config file handling and CLI argument resolution."""
from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
import secrets
import shlex
import sys
from pathlib import Path
from typing import Any, Optional

from .auth import normalize_team_domain
from .util import (
    DEFAULT_EXTRA_ALLOWED_DIRS,
    DEFAULT_MAX_FILE_BYTES,
    DUMMY_ACCESS_COMMON_NAME,
    is_loopback_host,
    log_line,
)


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_WAIT_SEC = 5.0
DEFAULT_MAX_WAIT_SEC = 60.0
DEFAULT_SESSION_TTL_SEC = 300.0
DEFAULT_TERM_GRACE_SEC = 5.0
DEFAULT_MAX_SESSIONS = 32
DEFAULT_MAX_CONCURRENT_WAITS = 16
DEFAULT_MAX_OUTPUT_BYTES = 10485760
DEFAULT_MAX_TOTAL_BYTES = 209715200


def _config_type_error(config_path: Path, key: str, want: str) -> None:
    sys.stderr.write(
        f"error: config '{config_path}': '{key}' must be {want}\n"
    )
    sys.exit(1)


def _cfg_string(
    config: dict[str, Any], config_path: Path, key: str
) -> Optional[str]:
    value = config.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        _config_type_error(config_path, key, "a string")
    return value


def _cfg_int(
    config: dict[str, Any], config_path: Path, key: str
) -> Optional[int]:
    value = config.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        _config_type_error(config_path, key, "an integer")
    return value


def _cfg_number(
    config: dict[str, Any], config_path: Path, key: str
) -> Optional[float]:
    value = config.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _config_type_error(config_path, key, "a number")
    result = float(value)
    if not math.isfinite(result):
        _config_type_error(config_path, key, "a finite number")
    return result


def _cfg_string_list(
    config: dict[str, Any], config_path: Path, key: str
) -> Optional[list[str]]:
    value = config.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not all(
        isinstance(entry, str) for entry in value
    ):
        _config_type_error(config_path, key, "a list of strings")
    return list(value)


def _load_config_file(config_path: Path) -> Optional[dict[str, Any]]:
    """Return the parsed config dict, or None when the file does not exist.

    Exits with code 1 when the file exists but is not a JSON object with a
    string 'auth_token'. The token value itself is never logged.
    """
    if not config_path.exists():
        return None
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"error: failed to read config '{config_path}': {exc}\n")
        sys.exit(1)
    if not isinstance(data, dict) or not isinstance(data.get("auth_token"), str):
        sys.stderr.write(
            f"error: config '{config_path}' must be a JSON object "
            "with a string 'auth_token'\n"
        )
        sys.exit(1)
    if not data["auth_token"]:
        sys.stderr.write(
            f"error: config '{config_path}': 'auth_token' must not be empty\n"
        )
        sys.exit(1)
    return data


def _create_config_file(
    config_path: Path,
    cwd: str,
    shell: str,
    values: dict[str, Any],
) -> str:
    """Create the config file (mode 600) with a generated token; return the token.

    Every supported key is written out with its effective value, so
    the generated file doubles as the list of available settings.
    """
    token = secrets.token_urlsafe(32)
    payload: dict[str, Any] = {
        "auth_token": token,
        "cwd": cwd,
        "shell": shell,
    }
    payload.update(values)
    payload["extra_allowed_dirs"] = list(DEFAULT_EXTRA_ALLOWED_DIRS)
    payload["path_prepend"] = []
    payload["access_common_name"] = DUMMY_ACCESS_COMMON_NAME
    payload["access_team_domain"] = ""
    payload["access_aud"] = ""
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, text.encode("utf-8"))
        finally:
            os.close(fd)
    except OSError as exc:
        sys.stderr.write(f"error: failed to create config '{config_path}': {exc}\n")
        sys.exit(1)
    log_line(f"created config file {str(config_path)!r} with a generated auth_token")
    return token


class _Args(argparse.Namespace):
    """argparse namespace with the attributes shrelay sets itself."""

    config_path: str
    extra_cwd_dirs: list[Path]
    path_prepend: list[Path]
    access_common_name: str
    access_team_domain: str
    access_aud: str


def parse_and_validate_args(
    argv: Optional[list[str]] = None,
) -> tuple[
    argparse.Namespace,
    list[ipaddress.IPv4Network | ipaddress.IPv6Network],
    list[str],
    Path,
]:
    parser = argparse.ArgumentParser(
        prog="shrelay.py",
        description="HTTP JSON daemon for executing commands with session management.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument(
        "--cwd",
        default=None,
        help="Working directory and file transfer root (default: current process cwd)",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to the JSON config file (default: ~/.config/shrelay.json)",
    )
    parser.add_argument(
        "--allow-cidr",
        action="append",
        default=[],
        help="Allowed client CIDR (repeatable; required for non-loopback bind)",
    )
    parser.add_argument(
        "--shell",
        default=None,
        help="Execution shell command prefix (default: config file value, else 'bash -c')",
    )
    parser.add_argument(
        "--default-wait",
        type=float,
        default=5.0,
        help="Default synchronous wait seconds for POST /exec (default: 5)",
    )
    parser.add_argument(
        "--max-wait",
        type=float,
        default=60.0,
        help="Maximum wait_sec for POST /exec (default: 60)",
    )
    parser.add_argument(
        "--session-ttl",
        type=float,
        default=300.0,
        help="Seconds to retain exited sessions (default: 300)",
    )
    parser.add_argument(
        "--max-output-bytes",
        type=int,
        default=10485760,
        help="Maximum buffered output bytes per session (default: 10485760)",
    )
    parser.add_argument(
        "--max-total-bytes",
        type=int,
        default=209715200,
        help="Maximum total buffered output bytes across sessions (default: 209715200)",
    )
    parser.add_argument(
        "--max-sessions",
        type=int,
        default=32,
        help="Maximum concurrent running sessions (default: 32)",
    )
    parser.add_argument(
        "--max-concurrent-waits",
        type=int,
        default=16,
        help="Maximum concurrent session waits (default: 16)",
    )
    parser.add_argument(
        "--term-grace",
        type=float,
        default=5.0,
        help="Grace seconds between SIGTERM and SIGKILL (default: 5)",
    )
    parser.add_argument(
        "--max-file-bytes",
        type=int,
        default=DEFAULT_MAX_FILE_BYTES,
        help="Maximum file transfer size in bytes for GET/PUT /file (default: 104857600)",
    )

    # Defaults stay None here: parse_and_validate_args resolves each
    # option as CLI value, then config file value, then the built-in
    # default. The help texts name the built-in defaults.
    parser.set_defaults(
        host=None,
        port=None,
        allow_cidr=None,
        default_wait=None,
        max_wait=None,
        session_ttl=None,
        term_grace=None,
        max_sessions=None,
        max_concurrent_waits=None,
        max_output_bytes=None,
        max_total_bytes=None,
        max_file_bytes=None,
    )
    args = parser.parse_args(argv, namespace=_Args())

    config_path = (
        Path(args.config).expanduser()
        if args.config
        else Path.home() / ".config" / "shrelay.json"
    )
    args.config_path = str(config_path)
    args.extra_cwd_dirs = []
    args.path_prepend = []
    args.access_common_name = ""
    args.access_team_domain = ""
    args.access_aud = ""
    config = _load_config_file(config_path)
    if config is not None:
        try:
            config_mode = config_path.stat().st_mode & 0o777
        except OSError:
            config_mode = 0
        if config_mode & 0o077:
            log_line(
                f"warning: config file {str(config_path)!r} has mode "
                f"{config_mode:03o} and is accessible by group or other "
                "users; it contains the auth_token and should be mode 600"
            )
        args.auth_token = config["auth_token"]
        cfg_cwd = config.get("cwd")
        cfg_shell = config.get("shell")
        if cfg_cwd is not None and not isinstance(cfg_cwd, str):
            sys.stderr.write(
                f"error: config '{config_path}': 'cwd' must be a string\n"
            )
            sys.exit(1)
        if cfg_shell is not None and not isinstance(cfg_shell, str):
            sys.stderr.write(
                f"error: config '{config_path}': 'shell' must be a string\n"
            )
            sys.exit(1)
        if args.cwd is None and isinstance(cfg_cwd, str):
            args.cwd = cfg_cwd
        if args.shell is None and isinstance(cfg_shell, str):
            args.shell = cfg_shell
        cfg_extra = config.get("extra_allowed_dirs")
        if cfg_extra is not None:
            if not isinstance(cfg_extra, list) or not all(
                isinstance(entry, str) for entry in cfg_extra
            ):
                sys.stderr.write(
                    f"error: config '{config_path}': 'extra_allowed_dirs' "
                    "must be a list of strings\n"
                )
                sys.exit(1)
            for entry in cfg_extra:
                try:
                    extra_path = Path(entry).expanduser().resolve()
                except (OSError, RuntimeError):
                    extra_path = None
                if extra_path is not None and extra_path.is_dir():
                    args.extra_cwd_dirs.append(extra_path)
                else:
                    log_line(
                        f"warning: ignoring extra_allowed_dirs entry {entry!r}: "
                        "not an existing directory"
                    )
        cfg_prepend = config.get("path_prepend")
        if cfg_prepend is not None:
            if not isinstance(cfg_prepend, list) or not all(
                isinstance(entry, str) for entry in cfg_prepend
            ):
                sys.stderr.write(
                    f"error: config '{config_path}': 'path_prepend' "
                    "must be a list of strings\n"
                )
                sys.exit(1)
            for entry in cfg_prepend:
                try:
                    prepend_path = Path(entry).expanduser().resolve()
                except (OSError, RuntimeError):
                    prepend_path = None
                if prepend_path is not None and prepend_path.is_dir():
                    args.path_prepend.append(prepend_path)
                else:
                    log_line(
                        f"warning: ignoring path_prepend entry {entry!r}: "
                        "not an existing directory"
                    )
        cfg_cn = config.get("access_common_name")
        if cfg_cn is not None and not isinstance(cfg_cn, str):
            sys.stderr.write(
                f"error: config '{config_path}': 'access_common_name' "
                "must be a string\n"
            )
            sys.exit(1)
        if isinstance(cfg_cn, str):
            args.access_common_name = cfg_cn
        for key in ("access_team_domain", "access_aud"):
            cfg_val = config.get(key)
            if cfg_val is not None and not isinstance(cfg_val, str):
                sys.stderr.write(
                    f"error: config '{config_path}': '{key}' "
                    "must be a string\n"
                )
                sys.exit(1)
            if isinstance(cfg_val, str):
                setattr(args, key, cfg_val)
        cfg_host = _cfg_string(config, config_path, "host")
        if args.host is None and cfg_host is not None:
            args.host = cfg_host
        cfg_port = _cfg_int(config, config_path, "port")
        if args.port is None and cfg_port is not None:
            args.port = cfg_port
        cfg_cidr = _cfg_string_list(config, config_path, "allow_cidr")
        if args.allow_cidr is None and cfg_cidr is not None:
            args.allow_cidr = cfg_cidr
        cfg_default_wait = _cfg_number(config, config_path, "default_wait")
        if args.default_wait is None and cfg_default_wait is not None:
            args.default_wait = cfg_default_wait
        cfg_max_wait = _cfg_number(config, config_path, "max_wait")
        if args.max_wait is None and cfg_max_wait is not None:
            args.max_wait = cfg_max_wait
        cfg_session_ttl = _cfg_number(config, config_path, "session_ttl")
        if args.session_ttl is None and cfg_session_ttl is not None:
            args.session_ttl = cfg_session_ttl
        cfg_term_grace = _cfg_number(config, config_path, "term_grace")
        if args.term_grace is None and cfg_term_grace is not None:
            args.term_grace = cfg_term_grace
        cfg_max_sessions = _cfg_int(config, config_path, "max_sessions")
        if args.max_sessions is None and cfg_max_sessions is not None:
            args.max_sessions = cfg_max_sessions
        cfg_max_concurrent_waits = _cfg_int(
            config, config_path, "max_concurrent_waits"
        )
        if (
            args.max_concurrent_waits is None
            and cfg_max_concurrent_waits is not None
        ):
            args.max_concurrent_waits = cfg_max_concurrent_waits
        cfg_max_output = _cfg_int(config, config_path, "max_output_bytes")
        if args.max_output_bytes is None and cfg_max_output is not None:
            args.max_output_bytes = cfg_max_output
        cfg_max_total = _cfg_int(config, config_path, "max_total_bytes")
        if args.max_total_bytes is None and cfg_max_total is not None:
            args.max_total_bytes = cfg_max_total
        cfg_max_file = _cfg_int(config, config_path, "max_file_bytes")
        if args.max_file_bytes is None and cfg_max_file is not None:
            args.max_file_bytes = cfg_max_file
        args.access_team_domain = normalize_team_domain(
            args.access_team_domain
        )
    if args.host is None:
        args.host = DEFAULT_HOST
    if args.port is None:
        args.port = DEFAULT_PORT
    if args.allow_cidr is None:
        args.allow_cidr = []
    if args.default_wait is None:
        args.default_wait = DEFAULT_WAIT_SEC
    if args.max_wait is None:
        args.max_wait = DEFAULT_MAX_WAIT_SEC
    if args.session_ttl is None:
        args.session_ttl = DEFAULT_SESSION_TTL_SEC
    if args.term_grace is None:
        args.term_grace = DEFAULT_TERM_GRACE_SEC
    if args.max_sessions is None:
        args.max_sessions = DEFAULT_MAX_SESSIONS
    if args.max_concurrent_waits is None:
        args.max_concurrent_waits = DEFAULT_MAX_CONCURRENT_WAITS
    if args.max_output_bytes is None:
        args.max_output_bytes = DEFAULT_MAX_OUTPUT_BYTES
    if args.max_total_bytes is None:
        args.max_total_bytes = DEFAULT_MAX_TOTAL_BYTES
    if args.max_file_bytes is None:
        args.max_file_bytes = DEFAULT_MAX_FILE_BYTES
    if args.shell is None:
        args.shell = "bash -c"

    if not (1 <= args.port <= 65535):
        sys.stderr.write(f"error: --port must be between 1 and 65535 (got {args.port})\n")
        sys.exit(2)
    if not all(
        math.isfinite(v)
        for v in (
            args.default_wait,
            args.max_wait,
            args.session_ttl,
            args.term_grace,
        )
    ):
        sys.stderr.write(
            "error: --default-wait, --max-wait, --session-ttl and "
            "--term-grace must be finite\n"
        )
        sys.exit(2)
    if args.default_wait < 0 or args.max_wait < 0:
        sys.stderr.write("error: --default-wait and --max-wait must be >= 0\n")
        sys.exit(2)
    if args.session_ttl < 0 or args.term_grace < 0:
        sys.stderr.write("error: --session-ttl and --term-grace must be >= 0\n")
        sys.exit(2)
    if (
        args.max_output_bytes <= 0
        or args.max_total_bytes <= 0
        or args.max_sessions <= 0
        or args.max_concurrent_waits <= 0
        or args.max_file_bytes <= 0
    ):
        sys.stderr.write(
            "error: --max-output-bytes, --max-total-bytes, --max-sessions, "
            "--max-concurrent-waits and --max-file-bytes must be > 0\n"
        )
        sys.exit(2)

    allow_networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for cidr in args.allow_cidr:
        try:
            net = ipaddress.ip_network(cidr, strict=True)
        except ValueError as exc:
            sys.stderr.write(f"error: invalid --allow-cidr '{cidr}': {exc}\n")
            sys.exit(2)
        allow_networks.append(net)

    if not is_loopback_host(args.host) and not allow_networks:
        sys.stderr.write(
            f"error: non-loopback bind '{args.host}' requires at least one --allow-cidr\n"
        )
        sys.exit(2)

    try:
        shell_argv = shlex.split(args.shell)
    except ValueError as exc:
        sys.stderr.write(f"error: invalid --shell '{args.shell}': {exc}\n")
        sys.exit(2)
    if not shell_argv:
        sys.stderr.write("error: --shell must not be empty\n")
        sys.exit(2)

    target_cwd = args.cwd if args.cwd is not None else os.getcwd()
    if not os.path.isdir(target_cwd):
        sys.stderr.write(
            f"error: --cwd '{target_cwd}' does not exist or is not a directory\n"
        )
        sys.exit(2)
    try:
        root_dir = Path(target_cwd).resolve()
    except OSError as exc:
        sys.stderr.write(f"error: failed to resolve --cwd '{target_cwd}': {exc}\n")
        sys.exit(2)

    if config is None:
        args.auth_token = _create_config_file(
            config_path,
            cwd=str(root_dir),
            shell=args.shell,
            values={
                "host": args.host,
                "port": args.port,
                "allow_cidr": list(args.allow_cidr),
                "default_wait": args.default_wait,
                "max_wait": args.max_wait,
                "session_ttl": args.session_ttl,
                "term_grace": args.term_grace,
                "max_sessions": args.max_sessions,
                "max_concurrent_waits": args.max_concurrent_waits,
                "max_output_bytes": args.max_output_bytes,
                "max_total_bytes": args.max_total_bytes,
                "max_file_bytes": args.max_file_bytes,
            },
        )
        args.access_common_name = DUMMY_ACCESS_COMMON_NAME
        for entry in DEFAULT_EXTRA_ALLOWED_DIRS:
            extra_path = Path(entry).expanduser().resolve()
            if extra_path.is_dir():
                args.extra_cwd_dirs.append(extra_path)
        log_line(
            f"created config file {str(config_path)!r}; exiting. "
            "Edit the config file, then start shrelay again"
        )
        sys.exit(0)

    if args.access_common_name and not (
        args.access_team_domain and args.access_aud
    ):
        log_line(
            "warning: Access JWT signature verification is disabled: "
            "access_team_domain and access_aud are not both set, so "
            "the common_name check uses the unverified JWT payload. "
            "Set both config values to enable signature verification"
        )
    if args.access_common_name == DUMMY_ACCESS_COMMON_NAME:
        log_line(
            "warning: access_common_name is still the placeholder "
            "YOUR_ACCESS_TOKEN_ID; set it to your Cloudflare Access "
            "service token Client ID, or to an empty string to "
            "disable the common_name check"
        )
    return args, allow_networks, shell_argv, root_dir
