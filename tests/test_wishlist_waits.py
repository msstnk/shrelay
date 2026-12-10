"""Wishlist: follow waits up to 600 seconds."""
import asyncio
import time

from aiohttp.test_utils import TestClient, TestServer

from shrelay.server import create_app
from shrelay.sessions import SessionManager

TOKEN = "test-token"
AUTH = {"Authorization": "Bearer " + TOKEN}


def _make_manager() -> SessionManager:
    return SessionManager(
        shell_argv=["bash", "-c"],
        max_sessions=8,
        max_output_bytes=1 << 20,
        max_total_bytes=8 << 20,
        session_ttl=300.0,
        term_grace=0.2,
    )


def _make_app(manager):
    import tempfile
    from pathlib import Path

    return create_app(
        manager=manager,
        allow_networks=[],
        default_wait=0.0,
        max_wait=60.0,
        root_dir=Path(tempfile.mkdtemp()),
        max_file_bytes=1 << 20,
        auth_token=TOKEN,
        extra_cwd_dirs=[],
        access_common_name="",
    )


async def _with_client(manager, scenario):
    client = TestClient(TestServer(_make_app(manager)))
    await client.start_server()
    try:
        await scenario(client)
    finally:
        await client.close()


def test_follow_timeout_600_accepted_601_rejected():
    async def scenario(client):
        resp = await client.post(
            "/exec", json={"command": "printf 'x\\n'", "wait_sec": 5}, headers=AUTH
        )
        sid = (await resp.json())["session_id"]
        resp = await client.get(
            f"/sessions/{sid}",
            params={"from": "1", "follow": "1", "timeout": "600"},
            headers=AUTH,
        )
        assert resp.status == 200
        resp = await client.get(
            f"/sessions/{sid}",
            params={"from": "1", "follow": "1", "timeout": "601"},
            headers=AUTH,
        )
        assert resp.status == 400
        assert (await resp.json())["error"]["code"] == "invalid_query"

    asyncio.run(_with_client(_make_manager(), scenario))


def test_follow_waits_for_late_output():
    async def scenario(client):
        resp = await client.post(
            "/exec",
            json={"command": "sleep 2; printf 'late\\n'", "wait_sec": 0},
            headers=AUTH,
        )
        sid = (await resp.json())["session_id"]
        start = time.monotonic()
        resp = await client.get(
            f"/sessions/{sid}",
            params={"from": "1", "follow": "1", "timeout": "30"},
            headers=AUTH,
        )
        elapsed = time.monotonic() - start
        assert resp.status == 200
        body = await resp.json()
        assert "late" in body["output"]
        assert elapsed >= 1.5

    asyncio.run(_with_client(_make_manager(), scenario))
