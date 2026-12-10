"""Wishlist: POST /exec output_to saves the full output to a file."""
import asyncio
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from shrelay.server import create_app
from shrelay.sessions import SessionManager

TOKEN = "test-token"
AUTH = {"Authorization": "Bearer " + TOKEN}


def _make_manager(
    max_output_bytes: int = 1 << 20, max_total_bytes: int = 8 << 20
) -> SessionManager:
    return SessionManager(
        shell_argv=["bash", "-c"],
        max_sessions=8,
        max_output_bytes=max_output_bytes,
        max_total_bytes=max_total_bytes,
        session_ttl=300.0,
        term_grace=0.2,
    )


def _make_app(manager, root, extras=()):
    return create_app(
        manager=manager,
        allow_networks=[],
        default_wait=0.0,
        max_wait=60.0,
        root_dir=root,
        max_file_bytes=1 << 20,
        auth_token=TOKEN,
        extra_cwd_dirs=list(extras),
        access_common_name="",
    )


async def _with_client(app, scenario):
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        await scenario(client)
    finally:
        await client.close()


def test_output_to_saves_output_and_reports_path(tmp_path):
    root = tmp_path / "root"
    root.mkdir()

    async def scenario(client):
        resp = await client.post(
            "/exec",
            json={
                "command": "printf 'alpha\\nbeta\\n'",
                "wait_sec": 5,
                "output_to": "logs/run.log",
            },
            headers=AUTH,
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["output_to"] == "logs/run.log"
        saved = (root / "logs" / "run.log").read_text(encoding="utf-8")
        assert saved == "alpha\nbeta\n"
        # The session payload keeps carrying output_to.
        resp = await client.get(
            f"/sessions/{body['session_id']}", headers=AUTH
        )
        assert (await resp.json())["output_to"] == "logs/run.log"

    asyncio.run(_with_client(_make_app(_make_manager(), root), scenario))


def test_output_to_captures_beyond_the_buffer_cap(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    manager = _make_manager(max_output_bytes=64, max_total_bytes=1 << 20)

    async def scenario(client):
        resp = await client.post(
            "/exec",
            json={
                "command": "for i in $(seq 1 20); do printf 'line-%02d-xxxx\\n' $i; done",
                "wait_sec": 5,
                "output_to": "full.log",
            },
            headers=AUTH,
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["dropped_lines"] > 0  # the buffer cap cut lines
        saved = (root / "full.log").read_text(encoding="utf-8")
        assert saved.count("line-") == 20  # the file has all of them

    asyncio.run(_with_client(_make_app(manager, root), scenario))


def test_output_to_outside_allowed_dirs_is_rejected(tmp_path):
    root = tmp_path / "root"
    root.mkdir()

    async def scenario(client):
        resp = await client.post(
            "/exec",
            json={
                "command": "printf 'x\\n'",
                "wait_sec": 5,
                "output_to": "../escape.log",
            },
            headers=AUTH,
        )
        assert resp.status == 400
        assert (await resp.json())["error"]["code"] == "invalid_path"
        resp = await client.get("/sessions", headers=AUTH)
        assert (await resp.json())["sessions"] == []

    asyncio.run(_with_client(_make_app(_make_manager(), root), scenario))


def test_output_to_into_extra_dir(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    extra = tmp_path / "extra"
    extra.mkdir()

    async def scenario(client):
        resp = await client.post(
            "/exec",
            json={
                "command": "printf 'to-extra\\n'",
                "wait_sec": 5,
                "output_to": "../extra/out.log",
            },
            headers=AUTH,
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["output_to"] == str(extra / "out.log")
        assert (extra / "out.log").read_text(encoding="utf-8") == "to-extra\n"

    asyncio.run(
        _with_client(_make_app(_make_manager(), root, extras=[extra]), scenario)
    )
