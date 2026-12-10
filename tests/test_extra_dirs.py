import asyncio
import subprocess
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from shrelay.paths import resolve_transfer_path
from shrelay.server import create_app
from shrelay.sessions import SessionManager

TOKEN = "test-token"
AUTH = {"Authorization": "Bearer " + TOKEN}


def test_resolve_transfer_path_extra_dirs(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    extra = tmp_path / "extra"
    extra.mkdir()
    target = extra / "f.txt"
    target.write_text("x")

    # Without extra_dirs an absolute path is still rejected.
    with pytest.raises(ValueError):
        resolve_transfer_path(root, str(target))
    # With extra_dirs it resolves.
    assert resolve_transfer_path(root, str(target), extra_dirs=[extra]) == (
        target.resolve()
    )
    # An absolute path outside every allowed directory is rejected.
    with pytest.raises(ValueError):
        resolve_transfer_path(root, "/etc/hostname", extra_dirs=[extra])
    # A relative path whose resolved form lands in an extra
    # directory is accepted (the rule resolve_exec_cwd applies).
    assert resolve_transfer_path(root, "../extra/f.txt", extra_dirs=[extra]) == (
        target.resolve()
    )


def _git(cwd, *args):
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(cwd),
            "GIT_CONFIG_NOSYSTEM": "1",
        },
    )


async def _with_client(root, extras, scenario):
    app = create_app(
        manager=SessionManager(
            shell_argv=["bash", "-c"],
            max_sessions=4,
            max_output_bytes=1 << 20,
            max_total_bytes=4 << 20,
            session_ttl=300.0,
            term_grace=0.2,
        ),
        allow_networks=[],
        default_wait=0.0,
        max_wait=60.0,
        root_dir=root,
        max_file_bytes=1 << 20,
        auth_token=TOKEN,
        extra_cwd_dirs=extras,
        access_common_name="",
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        await scenario(client)
    finally:
        await client.close()


def test_http_extra_dirs(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    extra_files = tmp_path / "extra-files"
    extra_files.mkdir()
    (extra_files / "hello.txt").write_text("hello extra\n")
    extra_repo = tmp_path / "extra-repo"
    extra_repo.mkdir()
    _git(extra_repo, "init", "-q", "-b", "main")
    _git(extra_repo, "config", "user.email", "t@example.com")
    _git(extra_repo, "config", "user.name", "Tester")
    (extra_repo / "a.txt").write_text("a\n")
    _git(extra_repo, "add", "a.txt")
    _git(extra_repo, "commit", "-q", "-m", "init")
    extras = [extra_files.resolve(), extra_repo.resolve()]

    async def scenario(client):
        # Git summary on a repo in an extra directory, by absolute path.
        resp = await client.get(
            "/git/summary", params={"path": str(extra_repo)}, headers=AUTH
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["branch"] == "main"
        assert body["dirty"] is False

        # Download from an extra directory.
        resp = await client.get(
            "/file", params={"path": str(extra_files / "hello.txt")}, headers=AUTH
        )
        assert resp.status == 200
        assert await resp.text() == "hello extra\n"

        # Directory listing of an extra directory.
        resp = await client.get(
            "/dir", params={"path": str(extra_files)}, headers=AUTH
        )
        assert resp.status == 200
        names = [e["name"] for e in (await resp.json())["entries"]]
        assert "hello.txt" in names

        # Upload into a new subdirectory of an extra directory.
        resp = await client.put(
            "/file",
            params={"path": str(extra_files / "sub" / "new.txt")},
            data=b"fresh bytes",
            headers=AUTH,
        )
        assert resp.status in (200, 201)
        assert (extra_files / "sub" / "new.txt").read_bytes() == b"fresh bytes"

        # Patch a file in an extra directory.
        target = extra_files / "hello.txt"
        resp = await client.get(
            "/file/meta", params={"path": str(target)}, headers=AUTH
        )
        sha = (await resp.json())["sha256"]
        diff = (
            "--- a/hello.txt\n"
            "+++ b/hello.txt\n"
            "@@ -1 +1 @@\n"
            "-hello extra\n"
            "+hello patched\n"
        )
        resp = await client.post(
            "/patch",
            json={"path": str(target), "diff": diff, "expected_sha256": sha},
            headers=AUTH,
        )
        assert resp.status == 200
        assert target.read_text() == "hello patched\n"

        # Outside every allowed directory stays rejected.
        resp = await client.get(
            "/file", params={"path": "/etc/hostname"}, headers=AUTH
        )
        assert resp.status == 400
        assert (await resp.json())["error"]["code"] == "invalid_path"
        resp = await client.get(
            "/git/summary", params={"path": "/etc"}, headers=AUTH
        )
        assert resp.status == 400

    asyncio.run(_with_client(root, extras, scenario))
