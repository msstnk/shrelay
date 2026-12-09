"""Dedicated wait pool: config plumbing and the 429 cap."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from shrelay.config import parse_and_validate_args
from shrelay.server import create_app
from shrelay.sessions import SessionManager

TOKEN = "test-token"
AUTH = {"Authorization": "Bearer " + TOKEN}


def write_config(td: str, extra: dict) -> Path:
    cfg = Path(td) / "shrelay.json"
    data = {"auth_token": "test-token", "cwd": td}
    data.update(extra)
    cfg.write_text(json.dumps(data), encoding="utf-8")
    return cfg


class TestWaitConfig(unittest.TestCase):
    def test_default_is_16(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = write_config(td, {})
            args, _nets, _shell, _root = parse_and_validate_args(
                ["--config", str(cfg)]
            )
            self.assertEqual(args.max_concurrent_waits, 16)

    def test_config_value_used(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = write_config(td, {"max_concurrent_waits": 3})
            args, _nets, _shell, _root = parse_and_validate_args(
                ["--config", str(cfg)]
            )
            self.assertEqual(args.max_concurrent_waits, 3)

    def test_cli_overrides_config(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = write_config(td, {"max_concurrent_waits": 3})
            args, _nets, _shell, _root = parse_and_validate_args(
                ["--config", str(cfg), "--max-concurrent-waits", "5"]
            )
            self.assertEqual(args.max_concurrent_waits, 5)

    def test_zero_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = write_config(td, {"max_concurrent_waits": 0})
            with self.assertRaises(SystemExit) as cm:
                parse_and_validate_args(["--config", str(cfg)])
            self.assertEqual(cm.exception.code, 2)

    def test_first_run_writes_default(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "shrelay.json"
            with self.assertRaises(SystemExit) as cm:
                parse_and_validate_args(["--config", str(cfg), "--cwd", td])
            self.assertEqual(cm.exception.code, 0)
            data = json.loads(cfg.read_text())
            self.assertEqual(data["max_concurrent_waits"], 16)


def make_manager() -> SessionManager:
    return SessionManager(
        shell_argv=["bash", "-c"],
        max_sessions=4,
        max_output_bytes=1 << 20,
        max_total_bytes=4 << 20,
        session_ttl=300.0,
        term_grace=0.2,
    )


async def _with_client(tmp_path, scenario, max_concurrent_waits=1):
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
        max_concurrent_waits=max_concurrent_waits,
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        await scenario(client, app)
    finally:
        await client.close()


async def _start_session(client) -> str:
    resp = await client.post(
        "/exec",
        json={"command": "printf 'ready\\n'; sleep 10", "wait_sec": 1},
        headers=AUTH,
    )
    assert resp.status == 200
    data = await resp.json()
    return data["session_id"]


def test_follow_rejected_when_waits_full(tmp_path):
    async def scenario(client, app):
        session_id = await _start_session(client)
        app["state"].active_waits = 1
        resp = await client.get(
            f"/sessions/{session_id}?follow=1&from=1&timeout=1",
            headers=AUTH,
        )
        assert resp.status == 429
        data = await resp.json()
        assert data["error"]["code"] == "too_many_waits"

    asyncio.run(_with_client(tmp_path, scenario, max_concurrent_waits=1))


def test_exec_wait_rejected_before_spawn_when_full(tmp_path):
    async def scenario(client, app):
        app["state"].active_waits = 1
        resp = await client.post(
            "/exec",
            json={"command": "true", "wait_sec": 1},
            headers=AUTH,
        )
        assert resp.status == 429
        data = await resp.json()
        assert data["error"]["code"] == "too_many_waits"
        resp = await client.get("/sessions", headers=AUTH)
        assert resp.status == 200
        data = await resp.json()
        assert data["sessions"] == []

    asyncio.run(_with_client(tmp_path, scenario, max_concurrent_waits=1))


def test_follow_works_under_cap(tmp_path):
    async def scenario(client, app):
        session_id = await _start_session(client)
        resp = await client.get(
            f"/sessions/{session_id}?follow=1&from=2&timeout=2",
            headers=AUTH,
        )
        assert resp.status == 200

    asyncio.run(_with_client(tmp_path, scenario, max_concurrent_waits=1))


def test_other_endpoints_responsive_during_wait(tmp_path):
    (tmp_path / "note.txt").write_text("hello", encoding="utf-8")

    async def scenario(client, app):
        session_id = await _start_session(client)

        async def do_follow():
            return await client.get(
                f"/sessions/{session_id}?follow=1&from=99&timeout=5",
                headers=AUTH,
            )

        follow_task = asyncio.create_task(do_follow())
        try:
            for _ in range(100):
                if app["state"].active_waits == 1:
                    break
                await asyncio.sleep(0.05)
            assert app["state"].active_waits == 1

            resp = await asyncio.wait_for(
                client.get("/healthz", headers=AUTH), timeout=3
            )
            assert resp.status == 200
            resp = await asyncio.wait_for(
                client.get("/file?path=note.txt", headers=AUTH), timeout=3
            )
            assert resp.status == 200
            assert (await resp.text()) == "hello"

            resp = await client.get(
                f"/sessions/{session_id}?follow=1&from=1&timeout=1",
                headers=AUTH,
            )
            assert resp.status == 429
        finally:
            follow_task.cancel()
            try:
                await follow_task
            except (asyncio.CancelledError, Exception):
                pass

    asyncio.run(_with_client(tmp_path, scenario, max_concurrent_waits=1))
