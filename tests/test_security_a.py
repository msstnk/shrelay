import asyncio
import hashlib

import pytest
from aiohttp.test_utils import TestClient, TestServer

from shrelay.server import ApiError, _compile_expect, create_app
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
# expect pattern length cap
# ---------------------------------------------------------------------------


def test_compile_expect_accepts_pattern_at_cap():
    assert _compile_expect("a" * 512) is not None


def test_compile_expect_rejects_pattern_over_cap():
    with pytest.raises(ApiError) as excinfo:
        _compile_expect("a" * 513)
    assert excinfo.value.status == 400
    assert excinfo.value.code == "invalid_expect"


# ---------------------------------------------------------------------------
# access-log value sanitiser
# ---------------------------------------------------------------------------


def test_sanitize_log_value_strips_cr_lf():
    from shrelay.server import _sanitize_log_value

    assert _sanitize_log_value("a\r\nb\nc\rd") == "abcd"
    assert _sanitize_log_value("plain value") == "plain value"
    assert _sanitize_log_value(123) == "123"


# ---------------------------------------------------------------------------
# deeply nested JSON body -> 400 invalid_json (not an unhandled 500)
# ---------------------------------------------------------------------------


def test_deeply_nested_json_body_is_invalid_json(tmp_path):
    async def scenario(client):
        depth = 10000
        payload = (
            b'{"command": "true", "pad": '
            + b"[" * depth
            + b"]" * depth
            + b"}"
        )
        resp = await client.post(
            "/exec",
            data=payload,
            headers={**AUTH, "Content-Type": "application/json"},
        )
        assert resp.status == 400
        body = await resp.json()
        assert body["error"]["code"] == "invalid_json"

    asyncio.run(_with_client(tmp_path, scenario))


# ---------------------------------------------------------------------------
# spawn input validation: NUL in command -> 400 invalid_command
# ---------------------------------------------------------------------------


def test_exec_rejects_nul_byte_in_command(tmp_path):
    async def scenario(client):
        resp = await client.post(
            "/exec",
            json={"command": "true\u0000x", "wait_sec": 0},
            headers=AUTH,
        )
        assert resp.status == 400
        body = await resp.json()
        assert body["error"]["code"] == "invalid_command"

    asyncio.run(_with_client(tmp_path, scenario))


# ---------------------------------------------------------------------------
# GET /file offset rule for empty files
# ---------------------------------------------------------------------------


def test_get_file_offset_on_empty_file(tmp_path):
    async def scenario(client):
        (tmp_path / "empty.bin").write_bytes(b"")
        (tmp_path / "abc.bin").write_bytes(b"abc")

        resp = await client.get(
            "/file", params={"path": "empty.bin", "offset": "5"}, headers=AUTH
        )
        assert resp.status == 416
        assert (await resp.json())["error"]["code"] == "range_not_satisfiable"

        resp = await client.get(
            "/file", params={"path": "empty.bin", "offset": "0"}, headers=AUTH
        )
        assert resp.status == 200
        assert await resp.read() == b""

        resp = await client.get(
            "/file", params={"path": "abc.bin", "offset": "3"}, headers=AUTH
        )
        assert resp.status == 416

        resp = await client.get(
            "/file", params={"path": "abc.bin", "offset": "1"}, headers=AUTH
        )
        assert resp.status == 200
        assert await resp.read() == b"bc"

    asyncio.run(_with_client(tmp_path, scenario))


# ---------------------------------------------------------------------------
# GET /dir reports symlinks themselves, not their targets
# ---------------------------------------------------------------------------


def test_dir_listing_does_not_follow_symlinks(tmp_path):
    async def scenario(client):
        real_dir = tmp_path / "realdir"
        real_dir.mkdir()
        (real_dir / "inner.txt").write_text("hello", encoding="utf-8")
        listed = tmp_path / "listed"
        listed.mkdir()
        dir_link = listed / "linkdir"
        dir_link.symlink_to(real_dir, target_is_directory=True)
        file_link = listed / "linkfile"
        file_link.symlink_to(real_dir / "inner.txt")

        resp = await client.get("/dir", params={"path": "listed"}, headers=AUTH)
        assert resp.status == 200
        entries = {e["name"]: e for e in (await resp.json())["entries"]}

        assert entries["linkdir"]["is_dir"] is False
        assert entries["linkdir"]["size"] == len(str(real_dir))
        assert entries["linkfile"]["is_dir"] is False
        assert entries["linkfile"]["size"] == len(str(real_dir / "inner.txt"))

    asyncio.run(_with_client(tmp_path, scenario))


# ---------------------------------------------------------------------------
# PUT expected_sha256: oversized existing file -> 413 before hashing
# ---------------------------------------------------------------------------


def test_put_expected_sha256_rejects_oversized_existing_file(tmp_path):
    async def scenario(client):
        content = b"x" * 100
        (tmp_path / "big.bin").write_bytes(content)
        expected = hashlib.sha256(content).hexdigest()
        resp = await client.put(
            "/file",
            params={"path": "big.bin", "expected_sha256": expected},
            data=b"data",
            headers=AUTH,
        )
        assert resp.status == 413
        assert (await resp.json())["error"]["code"] == "too_large"

    asyncio.run(_with_client(tmp_path, scenario, max_file_bytes=16))


# ---------------------------------------------------------------------------
# PUT expected_sha256 happy path and mismatch (restructure regression guard)
# ---------------------------------------------------------------------------


def test_put_expected_sha256_match_and_mismatch(tmp_path):
    async def scenario(client):
        target = tmp_path / "note.txt"
        target.write_text("old\n", encoding="utf-8")
        good = hashlib.sha256(b"old\n").hexdigest()

        resp = await client.put(
            "/file",
            params={"path": "note.txt", "expected_sha256": good},
            data=b"new\n",
            headers=AUTH,
        )
        assert resp.status == 200
        assert target.read_bytes() == b"new\n"

        resp = await client.put(
            "/file",
            params={"path": "note.txt", "expected_sha256": good},
            data=b"nope\n",
            headers=AUTH,
        )
        assert resp.status == 409
        assert (await resp.json())["error"]["code"] == "conflict"
        assert target.read_bytes() == b"new\n"

    asyncio.run(_with_client(tmp_path, scenario))
