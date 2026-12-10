"""Relative paths may resolve into an extra directory."""
import pytest
from aiohttp.test_utils import TestClient, TestServer

from shrelay.paths import resolve_transfer_path
from shrelay.server import create_app
from shrelay.sessions import SessionManager

TOKEN = "test-token"
AUTH = {"Authorization": "Bearer " + TOKEN}


def _layout(tmp_path):
    root = tmp_path / "root"
    extra = tmp_path / "extra"
    outside = tmp_path / "outside"
    for d in (root, extra, outside):
        d.mkdir()
    (extra / "note.txt").write_text("from-extra", encoding="utf-8")
    (root / "own.txt").write_text("from-root", encoding="utf-8")
    return root, extra, outside


def test_relative_path_resolving_into_extra_dir_is_allowed(tmp_path):
    root, extra, _outside = _layout(tmp_path)
    resolved = resolve_transfer_path(root, "../extra/note.txt", extra_dirs=[extra])
    assert resolved == extra / "note.txt"


def test_relative_path_resolving_outside_all_dirs_is_rejected(tmp_path):
    root, extra, _outside = _layout(tmp_path)
    with pytest.raises(ValueError):
        resolve_transfer_path(root, "../outside/note.txt", extra_dirs=[extra])


def test_relative_path_inside_root_is_unchanged(tmp_path):
    root, extra, _outside = _layout(tmp_path)
    resolved = resolve_transfer_path(root, "own.txt", extra_dirs=[extra])
    assert resolved == root / "own.txt"


def test_relative_path_escape_without_extra_dirs_is_rejected(tmp_path):
    root, _extra, _outside = _layout(tmp_path)
    with pytest.raises(ValueError):
        resolve_transfer_path(root, "../extra/note.txt")


def test_relative_check_parent_into_extra_dir_is_allowed(tmp_path):
    root, extra, _outside = _layout(tmp_path)
    resolved = resolve_transfer_path(
        root, "../extra/new.txt", check_parent=True, extra_dirs=[extra]
    )
    assert resolved == extra / "new.txt"


def test_relative_check_parent_outside_is_rejected(tmp_path):
    root, extra, _outside = _layout(tmp_path)
    with pytest.raises(ValueError):
        resolve_transfer_path(
            root, "../outside/new.txt", check_parent=True, extra_dirs=[extra]
        )


def _make_manager() -> SessionManager:
    return SessionManager(
        shell_argv=["bash", "-c"],
        max_sessions=4,
        max_output_bytes=1 << 20,
        max_total_bytes=4 << 20,
        session_ttl=300.0,
        term_grace=0.2,
    )


async def _scenario(client):
    resp = await client.get("/file?path=../extra/note.txt", headers=AUTH)
    assert resp.status == 200
    assert (await resp.text()) == "from-extra"
    resp = await client.get("/file?path=../outside/note.txt", headers=AUTH)
    assert resp.status == 400


def test_http_get_file_via_relative_path_into_extra_dir(tmp_path):
    import asyncio

    root, extra, _outside = _layout(tmp_path)
    app = create_app(
        manager=_make_manager(),
        allow_networks=[],
        default_wait=0.0,
        max_wait=60.0,
        root_dir=root,
        max_file_bytes=1 << 20,
        auth_token=TOKEN,
        extra_cwd_dirs=[extra],
        access_common_name="",
    )

    async def run():
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await _scenario(client)
        finally:
            await client.close()

    asyncio.run(run())
