import asyncio
import os
import stat
import subprocess
import threading
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from shrelay.config import parse_and_validate_args
from shrelay.server import create_app
from shrelay.sessions import SessionManager

TOKEN = "test-token"
AUTH = {"Authorization": "Bearer " + TOKEN}

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Test Author",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test Author",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def make_manager() -> SessionManager:
    return SessionManager(
        shell_argv=["bash", "-c"],
        max_sessions=4,
        max_output_bytes=1 << 20,
        max_total_bytes=4 << 20,
        session_ttl=300.0,
        term_grace=0.2,
    )


async def _with_client(tmp_path, scenario, max_file_bytes=1 << 20):
    app = create_app(
        manager=make_manager(),
        allow_networks=[],
        default_wait=0.0,
        max_wait=60.0,
        root_dir=tmp_path,
        max_file_bytes=max_file_bytes,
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


# ---------------------------------------------------------------------------
# H1: concurrent writes to the same path must not deadlock the daemon
# ---------------------------------------------------------------------------


def test_concurrent_puts_same_path_do_not_deadlock(tmp_path):
    """Two PUTs to the same path: the second must wait for the first
    one's lock without blocking the event loop.

    Request A is driven over a raw socket so its body can stall
    mid-upload while its handler holds the path lock, suspended in
    the upload stream. On the old threading.Lock implementation,
    request B's handler then blocked the whole event loop in
    Lock.acquire() and nothing ever progressed again.
    """

    async def scenario() -> None:
        app = create_app(
            manager=make_manager(),
            allow_networks=[],
            default_wait=0.0,
            max_wait=60.0,
            root_dir=tmp_path,
            max_file_bytes=1 << 26,
            auth_token=TOKEN,
            extra_cwd_dirs=[],
            access_common_name="",
        )
        server = TestServer(app)
        await server.start_server()
        try:
            port = server.port

            async def open_put(total_len: int):
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                head = (
                    "PUT /file?path=same.bin HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"Authorization: Bearer {TOKEN}\r\n"
                    f"Content-Length: {total_len}\r\n"
                    "\r\n"
                ).encode()
                writer.write(head)
                await writer.drain()
                return reader, writer

            async def read_status(reader) -> int:
                line = await asyncio.wait_for(reader.readline(), timeout=10)
                return int(line.split()[1])

            # A declares 1 MiB but sends only 4 KiB, then stalls: its
            # handler is now suspended in the upload stream, holding
            # the path lock.
            reader_a, writer_a = await open_put(1 << 20)
            writer_a.write(b"a" * 4096)
            await writer_a.drain()
            await asyncio.sleep(0.3)

            # B is a complete small PUT to the same path.
            reader_b, writer_b = await open_put(2)
            writer_b.write(b"bb")
            await writer_b.drain()

            # Completing A's body lets A finish and release the lock;
            # B then proceeds. (On the old code the loop is already
            # frozen inside B's handler and this write never runs.)
            writer_a.write(b"a" * ((1 << 20) - 4096))
            await writer_a.drain()

            assert await read_status(reader_a) in (200, 201)
            assert await read_status(reader_b) in (200, 201)
            writer_a.close()
            writer_b.close()
        finally:
            await server.close()

    outcome: dict = {}

    def runner():
        try:
            asyncio.run(scenario())
            outcome["ok"] = True
        except Exception as exc:  # noqa: BLE001
            outcome["error"] = repr(exc)

    # Run in a thread: if the event loop deadlocks, the join times out
    # and the test fails instead of hanging the whole suite.
    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join(timeout=30)
    assert not thread.is_alive(), "concurrent PUTs to the same path deadlocked"
    assert outcome.get("ok") is True, outcome.get("error")


# ---------------------------------------------------------------------------
# M1: a session ends when its main process exits, even if a descendant
# keeps the output pipes open
# ---------------------------------------------------------------------------


def test_session_exits_despite_descendant_holding_pipes():
    manager = make_manager()
    session = manager.create_session(
        command="echo done; sleep 30 &",
        cwd=None,
        env=None,
    )
    assert session.done_event.wait(5.0), "session stayed running"
    info = session.to_dict()
    assert info["status"] == "exited"
    assert info["exit_code"] == 0
    assert "done" in session.get_output_payload(tail=10)["output"]


# ---------------------------------------------------------------------------
# M2: non-finite numbers are rejected
# ---------------------------------------------------------------------------


def test_exec_rejects_nan_and_infinite_wait_sec(tmp_path):
    async def scenario(client):
        for literal in (b"NaN", b"Infinity", b"-Infinity"):
            resp = await client.post(
                "/exec",
                data=b'{"command": "true", "wait_sec": ' + literal + b"}",
                headers={**AUTH, "Content-Type": "application/json"},
            )
            assert resp.status == 400, literal
            body = await resp.json()
            assert body["error"]["code"] == "invalid_wait_sec"

    asyncio.run(_with_client(tmp_path, scenario))


def test_follow_rejects_nan_timeout(tmp_path):
    async def scenario(client):
        resp = await client.post(
            "/exec",
            json={"command": "sleep 5", "wait_sec": 0},
            headers=AUTH,
        )
        assert resp.status == 200
        session_id = (await resp.json())["session_id"]
        resp = await client.get(
            f"/sessions/{session_id}",
            params={"from": "1", "follow": "1", "timeout": "nan"},
            headers=AUTH,
        )
        assert resp.status == 400
        assert (await resp.json())["error"]["code"] == "invalid_query"
        await client.post(f"/sessions/{session_id}/kill", json={}, headers=AUTH)

    asyncio.run(_with_client(tmp_path, scenario))


def test_config_rejects_nan_number(tmp_path):
    cfg = tmp_path / "shrelay.json"
    cfg.write_text(
        '{"auth_token": "tok", "default_wait": NaN}\n', encoding="utf-8"
    )
    with pytest.raises(SystemExit):
        parse_and_validate_args(["--config", str(cfg), "--cwd", str(tmp_path)])


# ---------------------------------------------------------------------------
# M3: overwriting a file preserves its permissions
# ---------------------------------------------------------------------------


def test_put_and_patch_preserve_existing_mode(tmp_path):
    async def scenario(client):
        secret = tmp_path / "secret.txt"
        secret.write_text("old\n", encoding="utf-8")
        os.chmod(secret, 0o600)
        resp = await client.put(
            "/file", params={"path": "secret.txt"}, data=b"new\n", headers=AUTH
        )
        assert resp.status == 200
        assert stat.S_IMODE(secret.stat().st_mode) == 0o600

        script = tmp_path / "run.sh"
        script.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(script, 0o755)
        resp = await client.put(
            "/file",
            params={"path": "run.sh"},
            data=b"#!/bin/sh\necho hi\n",
            headers=AUTH,
        )
        assert resp.status == 200
        assert stat.S_IMODE(script.stat().st_mode) == 0o755

        diff = (
            "--- a/secret.txt\n"
            "+++ b/secret.txt\n"
            "@@ -1 +1 @@\n"
            "-new\n"
            "+newer\n"
        )
        resp = await client.post(
            "/patch", json={"path": "secret.txt", "diff": diff}, headers=AUTH
        )
        assert resp.status == 200
        assert secret.read_text(encoding="utf-8") == "newer\n"
        assert stat.S_IMODE(secret.stat().st_mode) == 0o600

    asyncio.run(_with_client(tmp_path, scenario))


# ---------------------------------------------------------------------------
# L3: /file/meta enforces the same size limit as the other file endpoints
# ---------------------------------------------------------------------------


def test_file_meta_enforces_size_limit(tmp_path):
    async def scenario(client):
        (tmp_path / "big.bin").write_bytes(b"x" * 100)
        resp = await client.get(
            "/file/meta", params={"path": "big.bin"}, headers=AUTH
        )
        assert resp.status == 413
        assert (await resp.json())["error"]["code"] == "too_large"

    asyncio.run(_with_client(tmp_path, scenario, max_file_bytes=16))


# ---------------------------------------------------------------------------
# M5: /git/diff must not execute repository-configured diff helpers
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        env=GIT_ENV,
        check=True,
    )


def test_git_diff_does_not_run_textconv(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(repo)],
        capture_output=True,
        env=GIT_ENV,
        check=True,
    )
    (repo / "data.txt").write_text("one\ntwo\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "initial")

    marker = tmp_path / "textconv-ran"
    (repo / ".gitattributes").write_text("data.txt diff=evil\n", encoding="utf-8")
    _git(repo, "config", "diff.evil.textconv", f"touch {marker}")
    (repo / "data.txt").write_text("one\nCHANGED\n", encoding="utf-8")

    async def scenario(client):
        resp = await client.get(
            "/git/diff", params={"path": "repo"}, headers=AUTH
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["total_files"] == 1

    asyncio.run(_with_client(tmp_path, scenario))
    assert not marker.exists(), "git diff executed the repo's textconv command"
