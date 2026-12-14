"""Regression tests for the session/access log format and short session ids.

Pins the log-line shapes that changed together with the 8-char session
ids:

- session ids are 8 lowercase hex chars, unique among the sessions a
  manager holds
- session_start / session_end put the variable / result fields first
  and id / pid last
- access lines carry the response status in a fixed field order
  (status, method, path) and never contain cf_ipcountry
"""

import asyncio
import re
import time

from tests.test_sessions import AUTH, _with_client, make_manager, run_session

_ID = r"[0-9a-f]{8}"


def _read_err_until(capsys, needle, timeout=5.0):
    """Accumulate captured stderr until needle appears (or timeout).

    session_end is logged from the session's wait thread just after
    done_event is set, so a single readouterr right after run_session
    can race it; poll briefly instead of sleeping a fixed amount.
    """
    text = ""
    deadline = time.monotonic() + timeout
    while needle not in text:
        text += capsys.readouterr().err
        if needle in text or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    return text


def test_session_ids_are_8_hex_chars_and_unique():
    manager = make_manager()
    ids = [run_session(manager, "true").session_id for _ in range(50)]
    for session_id in ids:
        assert re.fullmatch(_ID, session_id), session_id
    assert len(set(ids)) == len(ids)


def test_session_start_and_end_log_lines_put_id_and_pid_last(capsys):
    session = run_session(make_manager(), "true")
    err = _read_err_until(capsys, "session_end")

    start = re.search(rf"session_start command='true' id=({_ID}) pid=(\d+)", err)
    assert start is not None, err
    assert start.group(1) == session.session_id
    assert int(start.group(2)) == session.pid

    end = re.search(
        rf"session_end exit_code=0 term_signal=None elapsed=[0-9]+\.[0-9]{{3}}s "
        rf"id=({_ID}) pid=(\d+)",
        err,
    )
    assert end is not None, err
    assert end.group(1) == start.group(1)
    assert end.group(2) == start.group(2)


def test_access_log_lines_carry_status_and_no_cf_ipcountry(tmp_path, capsys):
    statuses = {}

    async def scenario(client):
        resp = await client.get("/healthz", headers=AUTH)
        statuses["healthz"] = resp.status
        resp = await client.get("/no-such-path", headers=AUTH)
        statuses["unknown"] = resp.status
        resp = await client.get("/healthz")
        statuses["no_auth"] = resp.status

    asyncio.run(_with_client(tmp_path, scenario))
    assert statuses == {"healthz": 200, "unknown": 404, "no_auth": 401}

    err = capsys.readouterr().err
    access_lines = [
        line
        for line in err.splitlines()
        if re.search(r"\[shrelay\] access status=", line)
    ]
    # Exactly one access line per request.
    assert len(access_lines) == 3, err

    by_status = {}
    for line in access_lines:
        match = re.search(r"access status=(\d+) method=(\S+) path=(\S+)", line)
        assert match is not None, line
        by_status[int(match.group(1))] = line
        assert "cf_ipcountry" not in line
    assert set(by_status) == {200, 404, 401}

    message200 = by_status[200].split("[shrelay] ", 1)[1]
    assert message200.startswith("access status=200 method=GET path=/healthz")
    assert "status=404" in by_status[404]
    assert "status=401" in by_status[401]
