"""aiohttp application: auth middleware and all endpoint handlers.

Behavior mirrors the former single-file http.server implementation.
Errors use the JSON form {"error": {"code", "message"}} throughout.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import stat
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from aiohttp import web
from aiohttp.web_exceptions import HTTPException

from .auth import (
    AccessJwtError,
    AccessJwtVerifier,
    decode_access_jwt_claims,
    reverse_hostname,
)
from .gitops import (
    GitError,
    get_diff,
    get_diff_file,
    get_show,
    get_status,
    get_summary,
)
from .locks import PathLockManager
from .patching import PatchError, _is_sha256_hex, apply_unified_diff
from .paths import (
    anchor_base,
    mkdirs_beneath,
    open_beneath,
    open_parent_beneath,
    resolve_exec_cwd,
    resolve_transfer_path,
)
from .sessions import SessionManager
from .util import (
    ALLOWED_SIGNALS,
    DEFAULT_TAIL_LINES,
    FILE_STREAM_CHUNK_SIZE,
    MAX_REQUEST_BODY_BYTES,
    REQUEST_IO_TIMEOUT_SEC,
    format_mtime_iso,
    log_line,
    normalize_ip,
)


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _error_response(status: int, code: str, message: str) -> web.Response:
    return web.json_response(
        {"error": {"code": code, "message": message}},
        status=status,
        dumps=_dumps,
    )


def _ok(payload: dict[str, Any], status: int = 200) -> web.Response:
    return web.json_response(payload, status=status, dumps=_dumps)


@dataclass
class DaemonState:
    manager: SessionManager
    allow_networks: list
    default_wait: float
    max_wait: float
    root_dir: Path
    max_file_bytes: int
    auth_token: str
    extra_cwd_dirs: list
    access_common_name: str
    access_verifier: Optional[AccessJwtVerifier] = None
    path_locks: PathLockManager = field(default_factory=PathLockManager)
    max_concurrent_waits: int = 16
    wait_executor: ThreadPoolExecutor = field(init=False)
    active_waits: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        self.wait_executor = ThreadPoolExecutor(
            max_workers=max(1, self.max_concurrent_waits),
            thread_name_prefix="shrelay-wait",
        )


def _state(request: web.Request) -> DaemonState:
    return request.app["state"]


async def _wait_in_pool(
    state: DaemonState, func: Callable[..., Any], *args: Any
) -> Any:
    """Run a blocking session wait on the dedicated wait executor.

    Session waits (exec waits and follow/expect long-polls) run on
    their own executor so they cannot starve the default executor
    used by file, git and session-control operations. At most
    max_concurrent_waits waits run at once; a wait request beyond
    that is rejected with 429 instead of queueing.
    """
    if state.active_waits >= state.max_concurrent_waits:
        raise ApiError(
            429, "too_many_waits", "maximum concurrent waits reached"
        )
    state.active_waits += 1
    try:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(state.wait_executor, func, *args)
    finally:
        state.active_waits -= 1


def _client_info(request: web.Request) -> dict[str, Any]:
    claims = decode_access_jwt_claims(request.headers.get("Cf-Access-Jwt-Assertion"))
    cf_ip = request.headers.get("CF-Connecting-IP")
    peer_ip = request.remote or ""
    source_ip = cf_ip or peer_ip
    return {
        "peer_ip": peer_ip,
        "cf_connecting_ip": cf_ip,
        "cf_ipcountry": request.headers.get("CF-IPCountry"),
        "cf_ray": request.headers.get("CF-Ray"),
        "access_common_name": claims.get("common_name"),
        "access_email": claims.get("email"),
        "access_country": claims.get("country"),
        "source_hostname": reverse_hostname(source_ip),
    }


def _sanitize_log_value(value: Any) -> str:
    """Render a value for a single log line, without CR/LF characters."""
    return str(value).replace("\r", "").replace("\n", "")


def _log_access(request: web.Request, status: int) -> None:
    info = _client_info(request)
    fields = [
        f"access status={status}",
        f"method={request.method}",
        f"path={_sanitize_log_value(request.path_qs)}",
    ]
    for key in (
        "cf_connecting_ip",
        "peer_ip",
        "access_common_name",
        "access_email",
        "source_hostname",
    ):
        value = info.get(key)
        if value:
            fields.append(f"{key}={_sanitize_log_value(value)}")
    log_line(" ".join(fields))


@web.middleware
async def error_middleware(request: web.Request, handler):
    try:
        return await handler(request)
    except ApiError as exc:
        return _error_response(exc.status, exc.code, exc.message)
    except HTTPException as exc:
        if exc.status == 404:
            return _error_response(404, "not_found", "endpoint not found")
        if exc.status == 405:
            return _error_response(405, "method_not_allowed", "method not allowed")
        if exc.status == 413:
            return _error_response(413, "payload_too_large", "request body too large")
        if exc.status == 400:
            return _error_response(400, "invalid_request", "bad request")
        raise


@web.middleware
async def auth_middleware(request: web.Request, handler):
    state = _state(request)

    if state.allow_networks:
        try:
            client_ip = normalize_ip(request.remote or "")
        except ValueError:
            _log_access(request, 403)
            return _error_response(403, "forbidden", "client IP not allowed")
        allowed = any(
            client_ip.version == net.version and client_ip in net
            for net in state.allow_networks
        )
        if not allowed:
            _log_access(request, 403)
            return _error_response(403, "forbidden", "client IP not allowed")

    header = request.headers.get("Authorization")
    authorized = False
    if header is not None:
        scheme, sep, token = header.partition(" ")
        if sep and scheme.lower() == "bearer" and hmac.compare_digest(
            token.encode("utf-8"), state.auth_token.encode("utf-8")
        ):
            authorized = True
    if not authorized:
        _log_access(request, 401)
        return _error_response(
            401, "unauthorized", "missing or invalid bearer token"
        )

    expected_cn = state.access_common_name
    if expected_cn:
        jwt_header = request.headers.get("Cf-Access-Jwt-Assertion")
        if state.access_verifier is not None:
            try:
                claims = await asyncio.to_thread(
                    state.access_verifier.verify, jwt_header
                )
            except AccessJwtError as exc:
                log_line(f"access denied: JWT verification failed ({exc})")
                _log_access(request, 403)
                return _error_response(
                    403,
                    "access_jwt_invalid",
                    "Cloudflare Access JWT failed verification",
                )
        else:
            claims = decode_access_jwt_claims(jwt_header)
        actual_cn = claims.get("common_name")
        if not isinstance(actual_cn, str) or not hmac.compare_digest(
            actual_cn.encode("utf-8"), expected_cn.encode("utf-8")
        ):
            log_line(
                "access denied: common_name mismatch "
                f"(presented {actual_cn!r})"
            )
            _log_access(request, 403)
            return _error_response(
                403,
                "access_identity_mismatch",
                "Cloudflare Access common_name does not match config",
            )

    try:
        response = await handler(request)
    except (ApiError, web.HTTPException) as exc:
        _log_access(request, exc.status)
        raise
    except Exception:
        _log_access(request, 500)
        raise
    _log_access(request, response.status)
    return response


def _raw_header(request: web.Request, name: str) -> Optional[str]:
    lname = name.lower().encode("ascii")
    for key, value in request.raw_headers:
        if key.lower() == lname:
            return value.decode("iso-8859-1")
    return None


def _has_raw_header(request: web.Request, name: str) -> bool:
    return _raw_header(request, name) is not None



async def _read_body_limited(request: web.Request) -> bytes:
    """Read the request body, aborting as soon as it passes the JSON limit.

    The body is consumed chunk by chunk and the 413 is raised the
    moment the limit is exceeded, so a JSON endpoint never buffers
    more than MAX_REQUEST_BODY_BYTES plus one chunk.
    """
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.content.iter_any():
        if not chunk:
            continue
        total += len(chunk)
        if total > MAX_REQUEST_BODY_BYTES:
            raise ApiError(
                413, "payload_too_large", "request body exceeds 1 MiB"
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def _read_json_body(
    request: web.Request, allow_empty: bool = False
) -> dict[str, Any]:
    """Read and parse a JSON object body up to MAX_REQUEST_BODY_BYTES."""
    te_value = (_raw_header(request, "Transfer-Encoding") or "").lower()
    has_cl = _has_raw_header(request, "Content-Length")

    if "chunked" in te_value and has_cl:
        raise ApiError(
            400,
            "invalid_request",
            "Content-Length must not be sent with chunked Transfer-Encoding",
        )

    try:
        raw = await asyncio.wait_for(
            _read_body_limited(request), timeout=REQUEST_IO_TIMEOUT_SEC
        )
    except asyncio.TimeoutError:
        raise ApiError(400, "invalid_request", "request body read timed out")

    if not raw:
        if allow_empty:
            return {}
        raise ApiError(400, "invalid_json", "request body must be JSON")

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise ApiError(400, "invalid_json", "invalid JSON body")

    if not isinstance(parsed, dict):
        raise ApiError(400, "invalid_request", "JSON body must be an object")

    return parsed


def _q(query, name: str) -> Optional[str]:
    vals = query.getall(name, None)
    if not vals:
        return None
    return vals[-1]


async def _healthz(request: web.Request) -> web.Response:
    return _ok({"ok": True})


async def _whoami(request: web.Request) -> web.Response:
    return _ok(_client_info(request))


async def _list_sessions(request: web.Request) -> web.Response:
    state = _state(request)
    return _ok({"sessions": state.manager.list_sessions()})


async def _get_session(request: web.Request) -> web.Response:
    state = _state(request)
    session = state.manager.get_session(request.match_info["session_id"])
    if session is None:
        raise ApiError(404, "not_found", "session not found")
    query = request.query

    has_tail = "tail" in query
    has_from = "from" in query
    has_lines = "lines" in query
    from_raw = _q(query, "from")
    lines_raw = _q(query, "lines")
    tail_raw = _q(query, "tail")

    if has_tail and (has_from or has_lines):
        raise ApiError(
            400, "invalid_query", "tail cannot be combined with from/lines"
        )
    if has_lines and not has_from:
        raise ApiError(400, "invalid_query", "lines requires from")

    follow_raw = _q(query, "follow")
    follow = False
    if follow_raw is not None:
        if follow_raw in ("1", "true"):
            follow = True
        elif follow_raw in ("0", "false"):
            follow = False
        else:
            raise ApiError(
                400, "invalid_query", "follow must be 1, 0, true or false"
            )
    if follow and not has_from:
        raise ApiError(400, "invalid_query", "follow requires from")

    timeout_raw = _q(query, "timeout")
    timeout_val = 25.0
    if timeout_raw is not None:
        if not follow:
            raise ApiError(400, "invalid_query", "timeout requires follow")
        try:
            timeout_val = float(timeout_raw)
        except ValueError:
            raise ApiError(
                400, "invalid_query", "timeout must be a number of seconds"
            )
        if timeout_val < 0 or timeout_val > MAX_FOLLOW_TIMEOUT_SEC:
            raise ApiError(
                400,
                "invalid_query",
                f"timeout must be between 0 and {MAX_FOLLOW_TIMEOUT_SEC:g}",
            )
        if not math.isfinite(timeout_val):
            raise ApiError(400, "invalid_query", "timeout must be finite")

    expect_raw = _q(query, "expect")
    expect_pattern: Optional[re.Pattern[str]] = None
    if expect_raw is not None:
        if not follow:
            raise ApiError(400, "invalid_query", "expect requires follow")
        expect_pattern = _compile_expect(expect_raw)

    if from_raw is not None:
        try:
            from_val = int(from_raw)
        except ValueError:
            raise ApiError(400, "invalid_query", "from must be an integer >= 1")
        if from_val < 1:
            raise ApiError(400, "invalid_query", "from must be >= 1")

        lines_val = DEFAULT_TAIL_LINES
        if lines_raw is not None:
            try:
                lines_val = int(lines_raw)
            except ValueError:
                raise ApiError(
                    400, "invalid_query", "lines must be a non-negative integer"
                )
            if lines_val < 0:
                raise ApiError(400, "invalid_query", "lines must be >= 0")

        matched_line: Optional[int] = None
        if follow:
            if expect_pattern is not None:
                matched_line = await _wait_in_pool(
                    state,
                    session.wait_for_match,
                    expect_pattern,
                    from_val,
                    timeout_val,
                )
            else:
                await _wait_in_pool(
                    state, session.wait_for_output, from_val, timeout_val
                )

        payload = session.get_output_payload(
            from_line=from_val, lines_count=lines_val
        )
        if expect_pattern is not None:
            payload["expect_matched"] = matched_line is not None
            payload["matched_line"] = matched_line
        return _ok(payload)

    tail_val = DEFAULT_TAIL_LINES
    if tail_raw is not None:
        try:
            tail_val = int(tail_raw)
        except ValueError:
            raise ApiError(
                400, "invalid_query", "tail must be a non-negative integer"
            )
        if tail_val < 0:
            raise ApiError(400, "invalid_query", "tail must be >= 0")

    return _ok(session.get_output_payload(tail=tail_val))


async def _delete_session(request: web.Request) -> web.Response:
    state = _state(request)
    result = state.manager.delete_session(request.match_info["session_id"])
    if result == "not_found":
        raise ApiError(404, "not_found", "session not found")
    if result == "running":
        raise ApiError(
            409, "session_running", "cannot delete a running session"
        )
    return _ok({"deleted": True})


def _display_path(state: DaemonState, target: Path) -> str:
    """Path for API responses: relative to the root directory when
    the target is under it, otherwise the absolute path (a target
    under an extra allowed directory)."""
    if target == state.root_dir or target.is_relative_to(state.root_dir):
        return target.relative_to(state.root_dir).as_posix()
    return str(target)


def _git_repo(request: web.Request) -> Path:
    state = _state(request)
    raw = _q(request.query, "path")
    try:
        return resolve_transfer_path(
            state.root_dir,
            raw,
            allow_empty=True,
            extra_dirs=state.extra_cwd_dirs,
        )
    except ValueError as exc:
        raise ApiError(400, "invalid_path", str(exc)) from exc


def _git_api_error(exc: GitError) -> ApiError:
    status = {"git_failed": 500, "not_found": 404}.get(exc.code, 400)
    return ApiError(status, exc.code, exc.message)


async def _git_status(request: web.Request) -> web.Response:
    state = _state(request)
    repo = _git_repo(request)
    try:
        result = await asyncio.to_thread(get_status, repo)
    except GitError as exc:
        raise _git_api_error(exc) from exc
    return _ok({"path": _display_path(state, repo), **result})


async def _git_summary(request: web.Request) -> web.Response:
    state = _state(request)
    repo = _git_repo(request)
    try:
        result = await asyncio.to_thread(get_summary, repo)
    except GitError as exc:
        raise _git_api_error(exc) from exc
    return _ok({"path": _display_path(state, repo), **result})


async def _git_diff(request: web.Request) -> web.Response:
    state = _state(request)
    repo = _git_repo(request)
    query = request.query

    base = _q(query, "base")

    staged_raw = _q(query, "staged")
    staged = False
    if staged_raw is not None:
        if staged_raw in ("1", "true"):
            staged = True
        elif staged_raw in ("0", "false"):
            staged = False
        else:
            raise ApiError(
                400, "invalid_query", "staged must be 1, 0, true or false"
            )

    preview_raw = _q(query, "preview")
    preview = 12
    if preview_raw is not None:
        try:
            preview = int(preview_raw)
        except ValueError:
            raise ApiError(400, "invalid_query", "preview must be an integer")
        if preview < 0 or preview > 40:
            raise ApiError(
                400, "invalid_query", "preview must be between 0 and 40"
            )

    file = _q(query, "file")
    if file is not None:
        if file == "":
            raise ApiError(400, "invalid_query", "file must not be empty")
        try:
            result = await asyncio.to_thread(
                get_diff_file, repo, base, staged, file
            )
        except GitError as exc:
            raise _git_api_error(exc) from exc
        return _ok({"path": _display_path(state, repo), **result})

    try:
        result = await asyncio.to_thread(get_diff, repo, base, staged, preview)
    except GitError as exc:
        raise _git_api_error(exc) from exc
    return _ok({"path": _display_path(state, repo), **result})


async def _git_show(request: web.Request) -> web.Response:
    state = _state(request)
    repo = _git_repo(request)
    ref = _q(request.query, "ref")
    if ref is None or ref == "":
        raise ApiError(400, "invalid_query", "ref is required")
    file = _q(request.query, "file")
    if file is None or file == "":
        raise ApiError(400, "invalid_query", "file is required")
    try:
        result = await asyncio.to_thread(get_show, repo, ref, file)
    except GitError as exc:
        raise _git_api_error(exc) from exc
    return _ok({"path": _display_path(state, repo), **result})


MAX_EXPECT_PATTERN_LENGTH = 512

# The daemon accepts long follow waits so a client can track a
# long-running command in one request. An intermediary (for
# example the tunnel) may still cut a held response earlier;
# clients resume from the last_line cursor when that happens.
MAX_FOLLOW_TIMEOUT_SEC = 600.0


def _compile_expect(raw: Any) -> Optional[re.Pattern[str]]:
    """Compile an expect regex, or None when the field is absent."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ApiError(400, "invalid_expect", "expect must be a string")
    if len(raw) > MAX_EXPECT_PATTERN_LENGTH:
        raise ApiError(
            400,
            "invalid_expect",
            f"expect pattern exceeds {MAX_EXPECT_PATTERN_LENGTH} characters",
        )
    try:
        return re.compile(raw)
    except re.error as exc:
        raise ApiError(
            400, "invalid_expect", f"invalid expect regex: {exc}"
        ) from exc


async def _exec(request: web.Request) -> web.Response:
    state = _state(request)
    body = await _read_json_body(request, allow_empty=False)

    command = body.get("command")
    if not isinstance(command, str) or command == "":
        raise ApiError(
            400, "invalid_command", "command must be a non-empty string"
        )

    wait_sec_raw = body.get("wait_sec")
    if wait_sec_raw is None:
        wait_sec = state.default_wait
    else:
        if isinstance(wait_sec_raw, bool) or not isinstance(
            wait_sec_raw, (int, float)
        ):
            raise ApiError(400, "invalid_wait_sec", "wait_sec must be a number")
        if wait_sec_raw < 0:
            raise ApiError(400, "invalid_wait_sec", "wait_sec must be >= 0")
        wait_sec = float(wait_sec_raw)
        if not math.isfinite(wait_sec):
            raise ApiError(400, "invalid_wait_sec", "wait_sec must be finite")
    wait_sec = min(wait_sec, state.max_wait)

    expect_pattern = _compile_expect(body.get("expect"))

    cwd_raw = body.get("cwd")
    cwd: Optional[str] = None
    if cwd_raw is not None:
        if not isinstance(cwd_raw, str):
            raise ApiError(400, "invalid_cwd", "cwd must be a string")
        resolved_cwd = resolve_exec_cwd(
            state.root_dir, state.extra_cwd_dirs, cwd_raw
        )
        if resolved_cwd is None:
            raise ApiError(
                400,
                "invalid_cwd",
                "cwd must be an existing directory under the root "
                "directory or an allowed extra directory",
            )
        cwd = str(resolved_cwd)

    env_raw = body.get("env")
    env: Optional[dict[str, str]] = None
    if env_raw is not None:
        if not isinstance(env_raw, dict):
            raise ApiError(
                400, "invalid_env", "env must be an object of string values"
            )
        for k, v in env_raw.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise ApiError(
                    400,
                    "invalid_env",
                    "env keys and values must all be strings",
                )
        env = env_raw

    output_to_raw = body.get("output_to")
    if output_to_raw is not None and not isinstance(output_to_raw, str):
        raise ApiError(400, "invalid_path", "output_to must be a string path")

    if wait_sec > 0 or expect_pattern is not None:
        if state.active_waits >= state.max_concurrent_waits:
            raise ApiError(
                429, "too_many_waits", "maximum concurrent waits reached"
            )

    sink = None
    sink_name = None
    if output_to_raw is not None:
        try:
            out_target = resolve_transfer_path(
                state.root_dir,
                output_to_raw,
                check_parent=True,
                extra_dirs=state.extra_cwd_dirs,
            )
        except ValueError as exc:
            raise ApiError(400, "invalid_path", str(exc)) from exc
        if out_target == state.root_dir:
            raise ApiError(400, "is_directory", "output_to is a directory")
        out_base = anchor_base(state.root_dir, state.extra_cwd_dirs, out_target)
        if out_base is None:
            raise ApiError(400, "invalid_path", "path escapes root directory")
        parent_rel = out_target.parent.relative_to(out_base).as_posix()
        try:
            await asyncio.to_thread(
                mkdirs_beneath,
                out_base,
                None if parent_rel == "." else parent_rel,
            )
            out_fd = await asyncio.to_thread(
                open_beneath,
                state.root_dir,
                output_to_raw,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC,
                0o644,
                extra_dirs=state.extra_cwd_dirs,
            )
        except ValueError as exc:
            raise ApiError(400, "invalid_path", str(exc)) from exc
        except IsADirectoryError:
            raise ApiError(
                400, "is_directory", "output_to is a directory"
            ) from None
        except OSError as exc:
            raise ApiError(
                500, "io_error", f"failed to open output_to: {exc}"
            ) from exc
        sink = os.fdopen(out_fd, "wb")
        sink_name = _display_path(state, out_target)

    try:
        session = state.manager.create_session(
            command=command,
            cwd=cwd,
            env=env,
            output_sink=sink,
            output_sink_name=sink_name,
        )
    except OverflowError:
        if sink is not None:
            sink.close()
        raise ApiError(
            429,
            "too_many_sessions",
            "maximum concurrent running sessions reached",
        )
    except OSError as exc:
        if sink is not None:
            sink.close()
        raise ApiError(500, "spawn_failed", f"failed to start process: {exc}")
    except ValueError as exc:
        if sink is not None:
            sink.close()
        raise ApiError(
            400, "invalid_command", f"invalid command or environment: {exc}"
        )

    matched_line: Optional[int] = None
    if wait_sec > 0:
        if expect_pattern is not None:
            matched_line = await _wait_in_pool(
                state, session.wait_for_match, expect_pattern, 1, wait_sec
            )
        else:
            await _wait_in_pool(state, session.done_event.wait, wait_sec)
    elif expect_pattern is not None:
        matched_line = await _wait_in_pool(
            state, session.find_match, expect_pattern, 1
        )

    payload = session.get_output_payload(tail=DEFAULT_TAIL_LINES)
    if expect_pattern is not None:
        payload["expect_matched"] = matched_line is not None
        payload["matched_line"] = matched_line
    return _ok(payload)


async def _input(request: web.Request) -> web.Response:
    state = _state(request)
    session = state.manager.get_session(request.match_info["session_id"])
    if session is None:
        raise ApiError(404, "not_found", "session not found")

    body = await _read_json_body(request, allow_empty=False)

    data = body.get("data", "")
    eof = body.get("eof", False)
    if not isinstance(data, str):
        raise ApiError(400, "invalid_request", "data must be a string")
    if not isinstance(eof, bool):
        raise ApiError(400, "invalid_request", "eof must be a boolean")
    if "data" not in body and "eof" not in body:
        raise ApiError(
            400,
            "invalid_request",
            "at least one of data or eof is required",
        )

    try:
        await asyncio.to_thread(session.write_stdin, data=data, eof=eof)
    except RuntimeError:
        raise ApiError(409, "session_exited", "session has already exited")
    except (BrokenPipeError, OSError):
        raise ApiError(409, "broken_pipe", "stdin pipe is broken or closed")

    return _ok(session.to_dict())


async def _signal(request: web.Request) -> web.Response:
    state = _state(request)
    session = state.manager.get_session(request.match_info["session_id"])
    if session is None:
        raise ApiError(404, "not_found", "session not found")

    body = await _read_json_body(request, allow_empty=False)

    sig_name = body.get("signal")
    if not isinstance(sig_name, str) or sig_name not in ALLOWED_SIGNALS:
        raise ApiError(
            400,
            "invalid_signal",
            "signal must be one of INT, TERM, KILL, HUP",
        )

    try:
        session.send_signal(ALLOWED_SIGNALS[sig_name])
    except RuntimeError:
        raise ApiError(409, "session_exited", "session has already exited")

    return _ok(session.to_dict())


async def _kill(request: web.Request) -> web.Response:
    state = _state(request)
    session = state.manager.get_session(request.match_info["session_id"])
    if session is None:
        raise ApiError(404, "not_found", "session not found")

    await _read_json_body(request, allow_empty=True)

    try:
        info = await asyncio.to_thread(state.manager.kill_session, session)
    except RuntimeError:
        raise ApiError(409, "session_exited", "session has already exited")

    return _ok(info)


async def _get_file(request: web.Request) -> web.StreamResponse:
    state = _state(request)
    query = request.query

    offset: Optional[int] = None
    limit: Optional[int] = None
    offset_raw = _q(query, "offset")
    if offset_raw is not None:
        try:
            offset = int(offset_raw)
        except ValueError:
            raise ApiError(
                400, "invalid_query", "offset must be a non-negative integer"
            )
        if offset < 0:
            raise ApiError(400, "invalid_query", "offset must be >= 0")
    limit_raw = _q(query, "limit")
    if limit_raw is not None:
        try:
            limit = int(limit_raw)
        except ValueError:
            raise ApiError(
                400, "invalid_query", "limit must be a positive integer"
            )
        if limit <= 0:
            raise ApiError(400, "invalid_query", "limit must be >= 1")

    raw_path = _q(query, "path")
    try:
        fd = await asyncio.to_thread(
            open_beneath,
            state.root_dir,
            raw_path,
            os.O_RDONLY | os.O_CLOEXEC,
            extra_dirs=state.extra_cwd_dirs,
        )
        fh = os.fdopen(fd, "rb")
    except ValueError as exc:
        raise ApiError(400, "invalid_path", str(exc))
    except (FileNotFoundError, NotADirectoryError):
        raise ApiError(404, "not_found", "file not found")
    except IsADirectoryError:
        raise ApiError(400, "is_directory", "target path is a directory")
    except OSError as exc:
        raise ApiError(500, "io_error", f"failed to open file: {exc}")

    try:
        fst = os.fstat(fh.fileno())
        if stat.S_ISDIR(fst.st_mode):
            raise ApiError(400, "is_directory", "target path is a directory")
        size = fst.st_size
        if size > state.max_file_bytes:
            raise ApiError(
                413,
                "too_large",
                f"file size exceeds limit ({state.max_file_bytes} bytes)",
            )

        start = offset if offset is not None else 0
        if start > 0 and start >= size:
            raise ApiError(
                416, "range_not_satisfiable", "offset exceeds file size"
            )
        end = size
        if limit is not None:
            end = min(size, start + limit)
        length = end - start

        headers = {"Content-Type": "application/octet-stream"}
        if (offset is not None or limit is not None) and length > 0:
            headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
        response = web.StreamResponse(status=200, headers=headers)
        response.content_length = length
        await response.prepare(request)

        if start > 0:
            await asyncio.to_thread(fh.seek, start)
        remaining = length
        while remaining > 0:
            chunk = await asyncio.to_thread(
                fh.read, min(FILE_STREAM_CHUNK_SIZE, remaining)
            )
            if not chunk:
                break
            try:
                await response.write(chunk)
            except (ConnectionResetError, asyncio.CancelledError):
                break
            remaining -= len(chunk)
        await response.write_eof()
        return response
    finally:
        fh.close()


async def _get_file_meta(request: web.Request) -> web.Response:
    state = _state(request)
    raw_path = _q(request.query, "path")
    try:
        fd = await asyncio.to_thread(
            open_beneath,
            state.root_dir,
            raw_path,
            os.O_RDONLY | os.O_CLOEXEC,
            extra_dirs=state.extra_cwd_dirs,
        )
    except ValueError as exc:
        raise ApiError(400, "invalid_path", str(exc))
    except (FileNotFoundError, NotADirectoryError):
        raise ApiError(404, "not_found", "file not found")
    except OSError as exc:
        raise ApiError(500, "io_error", f"failed to open file: {exc}")

    fst = os.fstat(fd)
    is_dir = stat.S_ISDIR(fst.st_mode)
    if not is_dir and fst.st_size > state.max_file_bytes:
        os.close(fd)
        raise ApiError(
            413,
            "too_large",
            f"file size exceeds limit ({state.max_file_bytes} bytes)",
        )
    sha256_hex: Optional[str] = None
    if is_dir:
        os.close(fd)
    else:
        with os.fdopen(fd, "rb") as fh:
            hasher = hashlib.sha256()
            total_read = 0
            try:
                while True:
                    chunk = await asyncio.to_thread(
                        fh.read, FILE_STREAM_CHUNK_SIZE
                    )
                    if not chunk:
                        break
                    total_read += len(chunk)
                    if total_read > state.max_file_bytes:
                        raise ApiError(
                            413,
                            "too_large",
                            f"file size exceeds limit ({state.max_file_bytes} bytes)",
                        )
                    hasher.update(chunk)
            except OSError as exc:
                raise ApiError(
                    500, "io_error", f"failed to read file: {exc}"
                )
            sha256_hex = hasher.hexdigest()

    try:
        target = resolve_transfer_path(
            state.root_dir, raw_path, extra_dirs=state.extra_cwd_dirs, allow_empty=False, check_parent=False
        )
        rel_path = _display_path(state, target)
    except ValueError:
        rel_path = raw_path or ""
    return _ok(
        {
            "path": rel_path,
            "size": fst.st_size,
            "mtime": format_mtime_iso(fst.st_mtime),
            "sha256": sha256_hex,
            "is_dir": is_dir,
        }
    )


def _list_dir_entries(dir_fd: int) -> list[dict[str, Any]]:
    """Collect a directory listing from an open directory fd (sync).

    Entries are stat'ed without following symlinks, so a symlink is
    reported with the link's own metadata and type.
    """
    entries: list[dict[str, Any]] = []
    for name in os.listdir(dir_fd):
        try:
            est = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            continue
        entries.append(
            {
                "name": name,
                "is_dir": stat.S_ISDIR(est.st_mode),
                "size": est.st_size,
                "mtime": format_mtime_iso(est.st_mtime),
            }
        )
    entries.sort(key=lambda item: item["name"])
    return entries


async def _get_dir(request: web.Request) -> web.Response:
    state = _state(request)
    raw_path = _q(request.query, "path")
    try:
        dir_fd = await asyncio.to_thread(
            open_beneath,
            state.root_dir,
            raw_path,
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC,
            allow_empty=True,
            extra_dirs=state.extra_cwd_dirs,
        )
    except ValueError as exc:
        raise ApiError(400, "invalid_path", str(exc))
    except FileNotFoundError:
        raise ApiError(404, "not_found", "directory not found")
    except NotADirectoryError:
        raise ApiError(400, "invalid_path", "target path is not a directory")
    except OSError as exc:
        raise ApiError(500, "io_error", f"failed to open directory: {exc}")

    try:
        entries = await asyncio.to_thread(_list_dir_entries, dir_fd)
    except OSError as exc:
        raise ApiError(500, "io_error", f"failed to list directory: {exc}")
    finally:
        os.close(dir_fd)

    return _ok({"entries": entries})


async def _put_file(request: web.Request) -> web.Response:
    state = _state(request)
    query = request.query

    if _has_raw_header(request, "Transfer-Encoding"):
        raise ApiError(
            400,
            "invalid_request",
            "Transfer-Encoding is not supported for file upload; "
            "use Content-Length",
        )

    raw_path = _q(query, "path")
    try:
        target = resolve_transfer_path(
            state.root_dir, raw_path, extra_dirs=state.extra_cwd_dirs, allow_empty=False, check_parent=True
        )
    except ValueError as exc:
        raise ApiError(400, "invalid_path", str(exc))

    overwrite = True
    ow_raw = _q(query, "overwrite")
    if ow_raw is not None:
        ow_val = ow_raw.lower()
        if ow_val == "true":
            overwrite = True
        elif ow_val == "false":
            overwrite = False
        else:
            raise ApiError(
                400, "invalid_query", "overwrite must be 'true' or 'false'"
            )

    expected_sha256: Optional[str] = None
    cand = _q(query, "expected_sha256")
    if cand is not None:
        if not _is_sha256_hex(cand):
            raise ApiError(
                400,
                "invalid_query",
                "expected_sha256 must be a 64-char hex string",
            )
        expected_sha256 = cand.lower()

    content_length_hdr = request.headers.get("Content-Length")
    if content_length_hdr is None:
        raise ApiError(411, "length_required", "Content-Length header is required")
    try:
        content_length = int(content_length_hdr)
    except ValueError:
        raise ApiError(400, "invalid_request", "invalid Content-Length")
    if content_length < 0:
        raise ApiError(400, "invalid_request", "invalid Content-Length")
    if content_length > state.max_file_bytes:
        raise ApiError(
            413,
            "too_large",
            f"file size exceeds limit ({state.max_file_bytes} bytes)",
        )

    if target == state.root_dir:
        raise ApiError(400, "is_directory", "target path is a directory")

    async with state.path_locks.acquire(target):
        try:
            target = resolve_transfer_path(
                state.root_dir, raw_path, extra_dirs=state.extra_cwd_dirs, allow_empty=False, check_parent=True
            )
        except ValueError as exc:
            raise ApiError(400, "invalid_path", str(exc))

        if target == state.root_dir:
            raise ApiError(400, "is_directory", "target path is a directory")

        # Open the existing file once, through the anchored open, and
        # take the existence check, the mode and the expected_sha256
        # verification all from that single fd, so they cannot be
        # split across two different resolutions of the target path.
        existed = False
        existing_mode: Optional[int] = None
        existing_fd: Optional[int] = None
        try:
            existing_fd = await asyncio.to_thread(
                open_beneath,
                state.root_dir,
                raw_path,
                os.O_RDONLY | os.O_CLOEXEC,
                extra_dirs=state.extra_cwd_dirs,
            )
        except ValueError as exc:
            raise ApiError(400, "invalid_path", str(exc))
        except FileNotFoundError:
            if target.is_symlink():
                existed = True
        except NotADirectoryError:
            raise ApiError(
                400, "invalid_path", "parent component is not a directory"
            )
        except IsADirectoryError:
            raise ApiError(400, "is_directory", "target path is a directory")
        except OSError as exc:
            raise ApiError(500, "io_error", f"failed to open target: {exc}")

        if existing_fd is not None:
            with os.fdopen(existing_fd, "rb") as fh:
                fst = os.fstat(fh.fileno())
                if stat.S_ISDIR(fst.st_mode):
                    raise ApiError(
                        400, "is_directory", "target path is a directory"
                    )
                existed = True
                existing_mode = stat.S_IMODE(fst.st_mode)
                if expected_sha256 is not None:
                    if fst.st_size > state.max_file_bytes:
                        raise ApiError(
                            413,
                            "too_large",
                            f"file size exceeds limit ({state.max_file_bytes} bytes)",
                        )
                    hasher_cur = hashlib.sha256()
                    try:
                        while True:
                            chunk = await asyncio.to_thread(
                                fh.read, FILE_STREAM_CHUNK_SIZE
                            )
                            if not chunk:
                                break
                            hasher_cur.update(chunk)
                    except OSError as exc:
                        raise ApiError(
                            500, "io_error", f"failed to read target: {exc}"
                        )
                    actual_sha = hasher_cur.hexdigest()
                    if actual_sha != expected_sha256:
                        raise ApiError(
                            409,
                            "conflict",
                            f"sha256 mismatch: expected {expected_sha256}, "
                            f"actual {actual_sha}",
                        )
        elif expected_sha256 is not None:
            raise ApiError(
                409,
                "conflict",
                "file does not exist; cannot verify expected_sha256",
            )

        if existed and not overwrite:
            raise ApiError(
                409, "conflict", "file already exists and overwrite is false"
            )

        parent_base = anchor_base(
            state.root_dir, state.extra_cwd_dirs, target
        )
        if parent_base is None:
            raise ApiError(400, "invalid_path", "path escapes root directory")
        parent_rel = target.parent.relative_to(parent_base).as_posix()
        try:
            mkdirs_beneath(
                parent_base, None if parent_rel == "." else parent_rel
            )
        except ValueError as exc:
            raise ApiError(400, "invalid_path", str(exc))
        except NotADirectoryError:
            raise ApiError(
                400, "invalid_path", "parent path is not a directory"
            )
        except OSError as exc:
            raise ApiError(
                500, "io_error", f"failed to create parent directory: {exc}"
            )

        try:
            parent_fd, base_name = open_parent_beneath(
                state.root_dir, raw_path, extra_dirs=state.extra_cwd_dirs
            )
        except ValueError as exc:
            raise ApiError(400, "invalid_path", str(exc))
        except OSError as exc:
            raise ApiError(
                500, "io_error", f"failed to open parent directory: {exc}"
            )

        tmp_name = f".{base_name}.shrelay-tmp-{uuid.uuid4().hex}"
        hasher = hashlib.sha256()
        written = 0

        def _discard_tmp() -> None:
            try:
                if parent_fd >= 0:
                    os.unlink(tmp_name, dir_fd=parent_fd)
                else:
                    os.unlink(target.parent / tmp_name)
            except OSError:
                pass

        try:
            if parent_fd >= 0:
                tmp_fd = os.open(
                    tmp_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
                    0o644,
                    dir_fd=parent_fd,
                )
            else:
                tmp_fd = os.open(
                    target.parent / tmp_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
                    0o644,
                )
            if existing_mode is not None:
                os.fchmod(tmp_fd, existing_mode)
            with os.fdopen(tmp_fd, "wb") as fh:
                async for chunk in request.content.iter_any():
                    if not chunk:
                        continue
                    await asyncio.to_thread(fh.write, chunk)
                    hasher.update(chunk)
                    written += len(chunk)
                await asyncio.to_thread(fh.flush)
            if written != content_length:
                raise EOFError("unexpected end of request body")
            if parent_fd >= 0:
                os.replace(
                    tmp_name,
                    base_name,
                    src_dir_fd=parent_fd,
                    dst_dir_fd=parent_fd,
                )
            else:
                os.replace(target.parent / tmp_name, target)
        except EOFError:
            _discard_tmp()
            raise ApiError(400, "invalid_request", "incomplete request body")
        except Exception as exc:
            _discard_tmp()
            raise ApiError(500, "io_error", f"failed to write file: {exc}")
        finally:
            if parent_fd >= 0:
                os.close(parent_fd)

        status_code = 200 if existed else 201
        rel_path = _display_path(state, target)
        return _ok(
            {
                "path": rel_path,
                "size": written,
                "sha256": hasher.hexdigest(),
            },
            status=status_code,
        )


async def _patch(request: web.Request) -> web.Response:
    state = _state(request)
    body = await _read_json_body(request, allow_empty=False)

    raw_path = body.get("path")
    if not isinstance(raw_path, str) or raw_path == "":
        raise ApiError(
            400, "invalid_request", "path must be a non-empty string"
        )
    diff_text = body.get("diff")
    if not isinstance(diff_text, str) or diff_text == "":
        raise ApiError(
            400, "invalid_request", "diff must be a non-empty string"
        )
    expected_sha256 = body.get("expected_sha256")
    if expected_sha256 is not None:
        if not isinstance(expected_sha256, str) or not _is_sha256_hex(
            expected_sha256
        ):
            raise ApiError(
                400,
                "invalid_request",
                "expected_sha256 must be a 64-char hex string",
            )
        expected_sha256 = expected_sha256.lower()

    try:
        target = resolve_transfer_path(
            state.root_dir, raw_path, extra_dirs=state.extra_cwd_dirs, allow_empty=False, check_parent=True
        )
    except ValueError as exc:
        raise ApiError(400, "invalid_path", str(exc))

    if target == state.root_dir:
        raise ApiError(400, "is_directory", "target path is a directory")

    async with state.path_locks.acquire(target):
        try:
            target = resolve_transfer_path(
                state.root_dir, raw_path, extra_dirs=state.extra_cwd_dirs, allow_empty=False, check_parent=True
            )
        except ValueError as exc:
            raise ApiError(400, "invalid_path", str(exc))

        if target == state.root_dir:
            raise ApiError(400, "is_directory", "target path is a directory")

        try:
            fd = await asyncio.to_thread(
                open_beneath,
                state.root_dir,
                raw_path,
                os.O_RDONLY | os.O_CLOEXEC,
                extra_dirs=state.extra_cwd_dirs,
            )
            fh = os.fdopen(fd, "rb")
        except ValueError as exc:
            raise ApiError(400, "invalid_path", str(exc))
        except (FileNotFoundError, NotADirectoryError):
            raise ApiError(404, "not_found", "file not found")
        except IsADirectoryError:
            raise ApiError(400, "is_directory", "target path is a directory")
        except OSError as exc:
            raise ApiError(500, "io_error", f"failed to open file: {exc}")

        with fh:
            fst = os.fstat(fh.fileno())
            existing_mode = stat.S_IMODE(fst.st_mode)
            if stat.S_ISDIR(fst.st_mode):
                raise ApiError(
                    400, "is_directory", "target path is a directory"
                )
            if fst.st_size > state.max_file_bytes:
                raise ApiError(
                    413,
                    "too_large",
                    f"file size exceeds limit ({state.max_file_bytes} bytes)",
                )
            try:
                raw = await asyncio.to_thread(fh.read)
            except OSError as exc:
                raise ApiError(
                    500, "io_error", f"failed to read file: {exc}"
                )

        if expected_sha256 is not None:
            actual_sha = hashlib.sha256(raw).hexdigest()
            if actual_sha != expected_sha256:
                raise ApiError(
                    409,
                    "conflict",
                    f"sha256 mismatch: expected {expected_sha256}, "
                    f"actual {actual_sha}",
                )

        try:
            file_text = await asyncio.to_thread(raw.decode, "utf-8")
        except UnicodeDecodeError:
            raise ApiError(400, "invalid_file", "file is not valid UTF-8")

        if "\r\n" in file_text:
            raise ApiError(
                400,
                "invalid_file",
                "file uses CRLF line endings; patch supports LF only",
            )

        rel_path = _display_path(state, target)
        anchor = anchor_base(state.root_dir, state.extra_cwd_dirs, target)
        expected_path = (
            target.relative_to(anchor).as_posix()
            if anchor is not None
            else rel_path
        )
        try:
            new_text, patch_stats = await asyncio.to_thread(
                apply_unified_diff, file_text, diff_text,
                expected_path=expected_path,
            )
        except PatchError as exc:
            status_code = 400 if exc.code == "invalid_diff" else 409
            raise ApiError(status_code, exc.code, exc.message)

        new_raw = await asyncio.to_thread(new_text.encode, "utf-8")
        if len(new_raw) > state.max_file_bytes:
            raise ApiError(
                413,
                "too_large",
                f"patched size exceeds limit ({state.max_file_bytes} bytes)",
            )

        try:
            parent_fd, base_name = open_parent_beneath(
                state.root_dir, raw_path, extra_dirs=state.extra_cwd_dirs
            )
        except ValueError as exc:
            raise ApiError(400, "invalid_path", str(exc))
        except OSError as exc:
            raise ApiError(
                500, "io_error", f"failed to open parent directory: {exc}"
            )

        tmp_name = f".{base_name}.shrelay-tmp-{uuid.uuid4().hex}"

        def _write_patched() -> None:
            if parent_fd >= 0:
                tmp_fd = os.open(
                    tmp_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
                    0o644,
                    dir_fd=parent_fd,
                )
                os.fchmod(tmp_fd, existing_mode)
                with os.fdopen(tmp_fd, "wb") as out:
                    out.write(new_raw)
                    out.flush()
                os.replace(
                    tmp_name,
                    base_name,
                    src_dir_fd=parent_fd,
                    dst_dir_fd=parent_fd,
                )
            else:
                tmp_path = target.parent / tmp_name
                with open(tmp_path, "wb") as out:
                    out.write(new_raw)
                    out.flush()
                os.chmod(tmp_path, existing_mode)
                os.replace(tmp_path, target)

        try:
            await asyncio.to_thread(_write_patched)
        except OSError as exc:
            try:
                if parent_fd >= 0:
                    os.unlink(tmp_name, dir_fd=parent_fd)
                else:
                    os.unlink(target.parent / tmp_name)
            except OSError:
                pass
            raise ApiError(500, "io_error", f"failed to write file: {exc}")
        finally:
            if parent_fd >= 0:
                os.close(parent_fd)

        rel_path = _display_path(state, target)
        return _ok(
            {
                "path": rel_path,
                "size": len(new_raw),
                "sha256": hashlib.sha256(new_raw).hexdigest(),
                "hunks_applied": patch_stats["hunks"],
                "lines_added": patch_stats["lines_added"],
                "lines_removed": patch_stats["lines_removed"],
            }
        )


def create_app(
    *,
    manager: SessionManager,
    allow_networks: list,
    default_wait: float,
    max_wait: float,
    root_dir: Path,
    max_file_bytes: int,
    auth_token: str,
    extra_cwd_dirs: list,
    access_common_name: str,
    access_team_domain: str = "",
    access_aud: str = "",
    max_concurrent_waits: int = 16,
) -> web.Application:
    app = web.Application(
        middlewares=[error_middleware, auth_middleware],
        client_max_size=max_file_bytes,
    )
    app["state"] = DaemonState(
        manager=manager,
        allow_networks=allow_networks,
        default_wait=default_wait,
        max_wait=max_wait,
        root_dir=root_dir,
        max_file_bytes=max_file_bytes,
        auth_token=auth_token,
        extra_cwd_dirs=extra_cwd_dirs,
        access_common_name=access_common_name,
        access_verifier=(
            AccessJwtVerifier(access_team_domain, access_aud)
            if access_team_domain and access_aud
            else None
        ),
        max_concurrent_waits=max_concurrent_waits,
    )

    async def _close_wait_executor(_app: web.Application) -> None:
        app["state"].wait_executor.shutdown(wait=False)

    app.on_cleanup.append(_close_wait_executor)
    app.router.add_get("/healthz", _healthz)
    app.router.add_get("/whoami", _whoami)
    app.router.add_get("/sessions", _list_sessions)
    app.router.add_get("/sessions/{session_id}", _get_session)
    app.router.add_delete("/sessions/{session_id}", _delete_session)
    app.router.add_post("/exec", _exec)
    app.router.add_post("/patch", _patch)
    app.router.add_post("/sessions/{session_id}/input", _input)
    app.router.add_post("/sessions/{session_id}/signal", _signal)
    app.router.add_post("/sessions/{session_id}/kill", _kill)
    app.router.add_get("/file", _get_file)
    app.router.add_get("/file/meta", _get_file_meta)
    app.router.add_get("/dir", _get_dir)
    app.router.add_put("/file", _put_file)
    app.router.add_get("/git/status", _git_status)
    app.router.add_get("/git/summary", _git_summary)
    app.router.add_get("/git/diff", _git_diff)
    app.router.add_get("/git/show", _git_show)
    return app
