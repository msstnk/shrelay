import asyncio
import time

from aiohttp.test_utils import TestClient, TestServer

from shrelay.server import create_app
from shrelay.sessions import SessionManager

TOKEN = "test-token"
AUTH = {"Authorization": "Bearer " + TOKEN}


def make_manager():
    return SessionManager(
        shell_argv=["bash", "-c"],
        max_sessions=8,
        max_output_bytes=1 << 20,
        max_total_bytes=8 << 20,
        session_ttl=300.0,
        term_grace=0.2,
    )


def run_session(manager, command):
    session = manager.create_session(command=command, cwd=None, env=None)
    assert session.done_event.wait(10)
    return session


def test_payload_last_line_tail():
    session = run_session(make_manager(), "printf 'a\\nb\\nc\\n'")
    payload = session.get_output_payload(tail=80)
    assert payload["output"] == "a\nb\nc\n"
    assert payload["first_line"] == 1
    assert payload["last_line"] == 3
    assert payload["total_lines"] == 3


def test_payload_last_line_from():
    session = run_session(make_manager(), "printf 'a\\nb\\nc\\n'")
    payload = session.get_output_payload(from_line=2, lines_count=10)
    assert payload["output"] == "b\nc\n"
    assert payload["first_line"] == 2
    assert payload["last_line"] == 3


def test_payload_last_line_beyond_end():
    session = run_session(make_manager(), "printf 'a\\nb\\nc\\n'")
    payload = session.get_output_payload(from_line=4, lines_count=10)
    assert payload["output"] == ""
    assert payload["first_line"] == 0
    # Cursor semantics: with nothing selected, last_line reports the
    # current end of the buffer so a client can continue polling with
    # from = last_line + 1.
    assert payload["last_line"] == 3


def test_wait_for_output_line_arrives():
    manager = make_manager()
    session = manager.create_session(
        command="echo first; sleep 0.6; echo second", cwd=None, env=None
    )
    start = time.monotonic()
    session.wait_for_output(2, 5.0)
    elapsed = time.monotonic() - start
    assert session.total_lines >= 2
    assert elapsed >= 0.5
    assert session.done_event.wait(10)


def test_wait_for_output_timeout():
    manager = make_manager()
    session = manager.create_session(command="sleep 0.8", cwd=None, env=None)
    start = time.monotonic()
    session.wait_for_output(1, 0.3)
    elapsed = time.monotonic() - start
    assert session.total_lines == 0
    assert 0.25 <= elapsed < 2.0
    assert session.done_event.wait(10)


def test_wait_for_output_exit_wakes():
    manager = make_manager()
    session = manager.create_session(
        command="echo only; sleep 0.3", cwd=None, env=None
    )
    start = time.monotonic()
    session.wait_for_output(2, 5.0)
    elapsed = time.monotonic() - start
    assert session.total_lines == 1
    assert session.status == "exited"
    assert elapsed < 2.0


async def _with_client(tmp_path, scenario):
    app = create_app(
        manager=make_manager(),
        allow_networks=[],
        default_wait=0.0,
        max_wait=60.0,
        root_dir=tmp_path,
        max_file_bytes=1 << 20,
        auth_token=TOKEN,
        extra_cwd_dirs=[],
        access_common_name="",
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        await scenario(client)
    finally:
        await client.close()


async def _start_session(client, command):
    resp = await client.post(
        "/exec", json={"command": command, "wait_sec": 0}, headers=AUTH
    )
    assert resp.status == 200
    return (await resp.json())["session_id"]


def test_follow_returns_new_output(tmp_path):
    async def scenario(client):
        session_id = await _start_session(
            client, "echo one; sleep 0.8; echo two"
        )
        start = time.monotonic()
        resp = await client.get(
            f"/sessions/{session_id}",
            params={"from": "2", "lines": "10", "follow": "1", "timeout": "5"},
            headers=AUTH,
        )
        elapsed = time.monotonic() - start
        assert resp.status == 200
        payload = await resp.json()
        assert "two" in payload["output"]
        assert payload["last_line"] == 2
        assert elapsed >= 0.7

    asyncio.run(_with_client(tmp_path, scenario))


def test_follow_timeout_returns_empty(tmp_path):
    async def scenario(client):
        session_id = await _start_session(client, "sleep 1.2")
        start = time.monotonic()
        resp = await client.get(
            f"/sessions/{session_id}",
            params={"from": "1", "follow": "1", "timeout": "0.4"},
            headers=AUTH,
        )
        elapsed = time.monotonic() - start
        assert resp.status == 200
        payload = await resp.json()
        assert payload["output"] == ""
        assert payload["total_lines"] == 0
        assert 0.35 <= elapsed < 1.2

    asyncio.run(_with_client(tmp_path, scenario))


def test_follow_already_available_returns_immediately(tmp_path):
    async def scenario(client):
        session_id = await _start_session(client, "echo done")
        # Give the session a moment to finish on its own.
        await asyncio.sleep(0.5)
        start = time.monotonic()
        resp = await client.get(
            f"/sessions/{session_id}",
            params={"from": "1", "follow": "1", "timeout": "5"},
            headers=AUTH,
        )
        elapsed = time.monotonic() - start
        assert resp.status == 200
        payload = await resp.json()
        assert "done" in payload["output"]
        assert elapsed < 1.0

    asyncio.run(_with_client(tmp_path, scenario))


def test_follow_validation(tmp_path):
    async def scenario(client):
        session_id = await _start_session(client, "true")
        cases = [
            {"follow": "1"},  # follow without from
            {"from": "1", "timeout": "5"},  # timeout without follow
            {"from": "1", "follow": "yes"},  # invalid follow value
            {"from": "1", "follow": "1", "timeout": "601"},  # timeout too large
            {"from": "1", "follow": "1", "timeout": "-1"},  # timeout negative
            {"tail": "5", "follow": "1"},  # follow with tail (no from)
        ]
        for params in cases:
            resp = await client.get(
                f"/sessions/{session_id}", params=params, headers=AUTH
            )
            assert resp.status == 400, params
            body = await resp.json()
            assert body["error"]["code"] == "invalid_query", params

    asyncio.run(_with_client(tmp_path, scenario))
