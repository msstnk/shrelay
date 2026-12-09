"""Security regression tests (cluster B): expect search bound,
reader pending-length accounting, stdin write loop, total-limit
enforcement throttling, config validation, reverse-DNS cache bound.
"""
import json
import os
import re
import socket
import time
from pathlib import Path
from unittest import mock

import pytest

from shrelay import auth
from shrelay.config import parse_and_validate_args
from shrelay.sessions import SessionManager


def make_manager(
    max_output_bytes: int = 1 << 22,
    max_total_bytes: int = 1 << 24,
) -> SessionManager:
    return SessionManager(
        shell_argv=["bash", "-c"],
        max_sessions=8,
        max_output_bytes=max_output_bytes,
        max_total_bytes=max_total_bytes,
        session_ttl=300.0,
        term_grace=0.2,
    )


def run_session(manager: SessionManager, command: str):
    session = manager.create_session(command=command, cwd=None, env=None)
    assert session.done_event.wait(10)
    return session


# --- Fix 1: bounded expect/find_match search -------------------------


def test_find_match_ignores_match_beyond_search_bound():
    manager = make_manager()
    session = run_session(
        manager, "python3 -c 'print(\"a\" * 70000 + \"NEEDLE\")'"
    )
    assert session.find_match(re.compile("NEEDLE"), 1) is None
    assert session.wait_for_match(re.compile("NEEDLE"), 1, 1.0) is None


def test_find_match_finds_match_within_search_bound():
    manager = make_manager()
    session = run_session(
        manager, "python3 -c 'print(\"NEEDLE\" + \"a\" * 70000)'"
    )
    assert session.find_match(re.compile("NEEDLE"), 1) == 1


# --- Fix 2: newline-free stream truncation behaviour unchanged ------


def test_newline_free_stream_truncation_unchanged():
    manager = make_manager(max_output_bytes=4096)
    stream = "0123456789" * 3000
    session = run_session(
        manager,
        "python3 -c 'import sys; sys.stdout.write(\"0123456789\" * 3000)'",
    )
    payload = session.get_output_payload(tail=10)
    assert payload["output"] == stream[-4096:] + "\n"
    assert session.dropped_bytes == len(stream) - 4096


# --- Fix 3: stdin write loop -----------------------------------------


def test_write_stdin_loops_over_short_writes():
    manager = make_manager()
    session = manager.create_session(command="cat", cwd=None, env=None)
    written = bytearray()

    def fake_write(view):
        n = min(2, len(view))
        written.extend(bytes(view[:n]))
        return n

    fake_stdin = mock.Mock()
    fake_stdin.write.side_effect = fake_write
    session.proc.stdin = fake_stdin
    session.write_stdin("abcdefghij", False)
    assert bytes(written) == b"abcdefghij"
    assert fake_stdin.write.call_count == 5
    manager.kill_session(session)


def test_write_stdin_zero_write_raises_broken_pipe():
    manager = make_manager()
    session = manager.create_session(command="cat", cwd=None, env=None)
    fake_stdin = mock.Mock()
    fake_stdin.write.return_value = 0
    session.proc.stdin = fake_stdin
    with pytest.raises(BrokenPipeError):
        session.write_stdin("x", False)
    manager.kill_session(session)


# --- Fix 5: total-limit enforcement throttling -----------------------


def test_total_limit_scan_is_throttled_under_cap():
    manager = make_manager()
    with mock.patch.object(
        SessionManager, "enforce_total_bytes_limit", autospec=True
    ) as mocked:
        run_session(manager, "printf 'a\\nb\\nc\\n'")
    assert mocked.call_count == 0


def test_total_limit_still_evicts_oldest_exited():
    manager = make_manager(max_total_bytes=100)
    line = "a" * 80
    first = run_session(manager, f"printf '{line}\\n'")
    second = run_session(manager, f"printf '{line}\\n'")
    assert manager.get_session(first.session_id) is None
    assert manager.get_session(second.session_id) is not None


# --- Fixes 6-8: config validation ------------------------------------


def write_config(tmp_path: Path, extra: dict) -> Path:
    cfg = tmp_path / "shrelay.json"
    data = {"auth_token": "test-token", "cwd": str(tmp_path)}
    data.update(extra)
    cfg.write_text(json.dumps(data), encoding="utf-8")
    return cfg


def test_empty_auth_token_rejected(tmp_path):
    cfg = write_config(tmp_path, {"auth_token": ""})
    with pytest.raises(SystemExit) as excinfo:
        parse_and_validate_args(["--config", str(cfg)])
    assert excinfo.value.code == 1


def test_allow_cidr_with_host_bits_rejected_from_config(tmp_path):
    cfg = write_config(
        tmp_path, {"host": "0.0.0.0", "allow_cidr": ["10.0.0.5/24"]}
    )
    with pytest.raises(SystemExit) as excinfo:
        parse_and_validate_args(["--config", str(cfg)])
    assert excinfo.value.code == 2


def test_allow_cidr_with_host_bits_rejected_from_cli(tmp_path):
    cfg = write_config(tmp_path, {})
    with pytest.raises(SystemExit) as excinfo:
        parse_and_validate_args(
            [
                "--config",
                str(cfg),
                "--host",
                "0.0.0.0",
                "--allow-cidr",
                "10.0.0.5/24",
            ]
        )
    assert excinfo.value.code == 2


def test_allow_cidr_network_address_accepted(tmp_path):
    cfg = write_config(
        tmp_path, {"host": "0.0.0.0", "allow_cidr": ["10.0.0.0/24"]}
    )
    _args, networks, _shell_argv, _root = parse_and_validate_args(
        ["--config", str(cfg)]
    )
    assert [str(n) for n in networks] == ["10.0.0.0/24"]


def test_config_permission_warning_for_group_readable(tmp_path, capsys):
    cfg = write_config(tmp_path, {})
    os.chmod(cfg, 0o644)
    parse_and_validate_args(["--config", str(cfg)])
    assert "mode 600" in capsys.readouterr().err


def test_config_permission_no_warning_for_600(tmp_path, capsys):
    cfg = write_config(tmp_path, {})
    os.chmod(cfg, 0o600)
    parse_and_validate_args(["--config", str(cfg)])
    assert "mode 600" not in capsys.readouterr().err


# --- Fix 9: reverse-DNS cache bound ----------------------------------


def test_reverse_hostname_cache_is_bounded(monkeypatch):
    with auth._HOSTNAME_LOCK:
        auth._HOSTNAME_CACHE.clear()
        auth._HOSTNAME_PENDING.clear()
    monkeypatch.setattr(
        socket, "gethostbyaddr", lambda ip: (f"host-{ip}", [], [ip])
    )
    total = 1024 + 5
    for i in range(total):
        auth.reverse_hostname(f"10.0.{i // 256}.{i % 256}")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        with auth._HOSTNAME_LOCK:
            if not auth._HOSTNAME_PENDING:
                break
        time.sleep(0.01)
    with auth._HOSTNAME_LOCK:
        size = len(auth._HOSTNAME_CACHE)
        auth._HOSTNAME_CACHE.clear()
    assert size <= 1024
