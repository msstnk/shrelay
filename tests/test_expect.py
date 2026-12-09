import asyncio
import re
import time

from aiohttp.test_utils import TestClient, TestServer

from shrelay.server import create_app
from shrelay.sessions import SessionManager

TOKEN = "test-token"
AUTH = {"Authorization": "Bearer " + TOKEN}


def make_manager() -> SessionManager:
    return SessionManager(
        shell_argv=["bash", "-c"],
        max_sessions=4,
        max_output_bytes=1 << 20,
        max_total_bytes=4 << 20,
        session_ttl=300.0,
        term_grace=0.2,
    )


def test_wait_for_match_arrives_before_exit():
    manager = make_manager()
    session = manager.create_session(
        command="echo start; sleep 0.5; echo READY now; sleep 2",
        cwd=None,
        env=None,
    )
    started = time.monotonic()
    matched = session.wait_for_match(re.compile(r"READY"), 1, 5.0)
    elapsed = time.monotonic() - started
    assert matched == 2
    assert elapsed < 2.0, "must return at the match, not at exit"
    manager.kill_session(session)


def test_wait_for_match_no_match_returns_none_on_exit():
    manager = make_manager()
    session = manager.create_session(command="echo hello", cwd=None, env=None)
    assert session.wait_for_match(re.compile(r"ZZZ"), 1, 5.0) is None


def test_wait_for_match_timeout():
    manager = make_manager()
    session = manager.create_session(command="sleep 2", cwd=None, env=None)
    started = time.monotonic()
    matched = session.wait_for_match(re.compile(r"READY"), 1, 0.3)
    elapsed = time.monotonic() - started
    assert matched is None
    assert 0.3 <= elapsed < 1.5
    manager.kill_session(session)


def test_find_match_respects_from_line():
    manager = make_manager()
    session = manager.create_session(
        command="printf 'READY\\nREADY\\n'", cwd=None, env=None
    )
    session.done_event.wait(5.0)
    pattern = re.compile(r"READY")
    assert session.find_match(pattern, 1) == 1
    assert session.find_match(pattern, 2) == 2
    assert session.find_match(pattern, 3) is None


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


def test_http_exec_expect(tmp_path):
    async def scenario(client):
        # Match arrives before exit: early return, session still running.
        started = time.monotonic()
        resp = await client.post(
            "/exec",
            json={
                "command": "echo boot; sleep 1; echo READY; sleep 5",
                "wait_sec": 10,
                "expect": "READY",
            },
            headers=AUTH,
        )
        elapsed = time.monotonic() - started
        assert resp.status == 200
        body = await resp.json()
        assert body["expect_matched"] is True
        assert body["matched_line"] == 2
        assert body["status"] == "running"
        assert elapsed < 8.0

        # No match: fields report it, session exited normally.
        resp = await client.post(
            "/exec",
            json={"command": "echo hi", "wait_sec": 5, "expect": "READY"},
            headers=AUTH,
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["expect_matched"] is False
        assert body["matched_line"] is None
        assert body["status"] == "exited"

        # No expect: the fields are absent.
        resp = await client.post(
            "/exec",
            json={"command": "echo hi", "wait_sec": 5},
            headers=AUTH,
        )
        body = await resp.json()
        assert "expect_matched" not in body

        # Invalid regex and wrong type are rejected.
        resp = await client.post(
            "/exec",
            json={"command": "echo hi", "expect": "("},
            headers=AUTH,
        )
        assert resp.status == 400
        assert (await resp.json())["error"]["code"] == "invalid_expect"
        resp = await client.post(
            "/exec",
            json={"command": "echo hi", "expect": 42},
            headers=AUTH,
        )
        assert resp.status == 400
        assert (await resp.json())["error"]["code"] == "invalid_expect"

    asyncio.run(_with_client(tmp_path, scenario))


def test_http_follow_expect(tmp_path):
    async def scenario(client):
        resp = await client.post(
            "/exec",
            json={
                "command": "echo line1; sleep 0.5; echo line2; sleep 0.5; echo line3",
                "wait_sec": 0,
            },
            headers=AUTH,
        )
        assert resp.status == 200
        session_id = (await resp.json())["session_id"]

        resp = await client.get(
            f"/sessions/{session_id}",
            params={"from": "1", "follow": "1", "timeout": "10", "expect": "line2"},
            headers=AUTH,
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["expect_matched"] is True
        assert body["matched_line"] == 2

        # expect without follow is rejected.
        resp = await client.get(
            f"/sessions/{session_id}",
            params={"expect": "line2"},
            headers=AUTH,
        )
        assert resp.status == 400
        assert (await resp.json())["error"]["code"] == "invalid_query"

    asyncio.run(_with_client(tmp_path, scenario))
