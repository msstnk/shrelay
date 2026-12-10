"""Wishlist: GET /git/show and the git-diff single-file mode."""
import asyncio
import os
import subprocess
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from shrelay.gitops import GitError, get_diff_file, get_show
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


def git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        env=GIT_ENV,
        check=True,
    )


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(repo)],
        capture_output=True,
        env=GIT_ENV,
        check=True,
    )
    (repo / "f.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
    (repo / "big.txt").write_text(
        "".join(f"line {i}\n" for i in range(60)), encoding="utf-8"
    )
    (repo / "bin.dat").write_bytes(b"\xff\xfe\x80\x81")
    (repo / "sub").mkdir()
    (repo / "sub" / "inner.txt").write_text("inner\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "initial commit")
    (repo / "f.txt").write_text("one\nTWO\nthree\n", encoding="utf-8")
    (repo / "big.txt").write_text(
        "".join(f"LINE {i}\n" for i in range(60)), encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "second commit")
    return repo


# --------------------------------------------------------------------------
# get_show
# --------------------------------------------------------------------------


def test_show_at_head_and_at_older_ref(tmp_path):
    repo = make_repo(tmp_path)
    head = get_show(repo, "main", "f.txt")
    assert head["content"] == "one\nTWO\nthree\n"
    assert head["size"] == len("one\nTWO\nthree\n")
    older = get_show(repo, "HEAD~1", "f.txt")
    assert older["content"] == "one\ntwo\nthree\n"


def test_show_missing_path_is_not_found(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(GitError) as excinfo:
        get_show(repo, "main", "nope.txt")
    assert excinfo.value.code == "not_found"


def test_show_directory_is_not_a_file(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(GitError) as excinfo:
        get_show(repo, "main", "sub")
    assert excinfo.value.code == "not_a_file"


def test_show_binary_content_rejected(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(GitError) as excinfo:
        get_show(repo, "main", "bin.dat")
    assert excinfo.value.code == "binary_content"


def test_show_invalid_ref_and_file(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(GitError) as excinfo:
        get_show(repo, "no-such-ref", "f.txt")
    assert excinfo.value.code == "invalid_ref"
    with pytest.raises(GitError) as excinfo:
        get_show(repo, "-evil", "f.txt")
    assert excinfo.value.code == "invalid_ref"
    for bad in ("../f.txt", "/abs.txt", "a/../f.txt", ""):
        with pytest.raises(GitError) as excinfo:
            get_show(repo, "main", bad)
        assert excinfo.value.code == "invalid_file", bad


# --------------------------------------------------------------------------
# get_diff_file
# --------------------------------------------------------------------------


def test_diff_file_returns_full_patch_for_one_file(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "big.txt").write_text(
        "".join(f"CHANGED {i}\n" for i in range(60)), encoding="utf-8"
    )
    (repo / "f.txt").write_text("one\nTWO\nthree\nfour\n", encoding="utf-8")
    result = get_diff_file(repo, None, False, "big.txt")
    added = [ln for ln in result["patch"].splitlines() if ln.startswith("+CHANGED")]
    assert len(added) == 60  # full patch, beyond the 40-line preview cap
    assert "f.txt" not in result["patch"]


def test_diff_file_unchanged_file_has_empty_patch(tmp_path):
    repo = make_repo(tmp_path)
    result = get_diff_file(repo, None, False, "f.txt")
    assert result["patch"] == ""


def test_diff_file_with_base(tmp_path):
    repo = make_repo(tmp_path)
    result = get_diff_file(repo, "HEAD~1", False, "f.txt")
    assert "+TWO" in result["patch"]


# --------------------------------------------------------------------------
# HTTP level
# --------------------------------------------------------------------------


def _make_manager() -> SessionManager:
    return SessionManager(
        shell_argv=["bash", "-c"],
        max_sessions=4,
        max_output_bytes=1 << 20,
        max_total_bytes=4 << 20,
        session_ttl=300.0,
        term_grace=0.2,
    )


def test_http_show_and_diff_file(tmp_path):
    repo = make_repo(tmp_path)

    async def run():
        app = create_app(
            manager=_make_manager(),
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
            resp = await client.get(
                "/git/show",
                params={"path": "repo", "ref": "HEAD~1", "file": "f.txt"},
                headers=AUTH,
            )
            assert resp.status == 200
            body = await resp.json()
            assert body["content"] == "one\ntwo\nthree\n"

            resp = await client.get(
                "/git/show",
                params={"path": "repo", "ref": "main", "file": "nope.txt"},
                headers=AUTH,
            )
            assert resp.status == 404
            assert (await resp.json())["error"]["code"] == "not_found"

            (repo / "big.txt").write_text(
                "".join(f"CHANGED {i}\n" for i in range(60)),
                encoding="utf-8",
            )
            resp = await client.get(
                "/git/diff",
                params={"path": "repo", "file": "big.txt"},
                headers=AUTH,
            )
            assert resp.status == 200
            body = await resp.json()
            assert body["file"] == "big.txt"
            assert body["patch"].count("+CHANGED") == 60
        finally:
            await client.close()

    asyncio.run(run())
