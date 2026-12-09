import asyncio
import os
import subprocess
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from shrelay.gitops import (
    GitError,
    get_diff,
    get_status,
    get_summary,
    mask_url,
    parse_config_z,
    parse_log,
    parse_name_status_z,
    parse_numstat_z,
    parse_status_v2,
)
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
    (repo / "f.txt").write_text("one\ntwo\nthree\nfour\nfive\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "initial commit")
    return repo


# ---------------------------------------------------------------------------
# Parser unit tests (canned -z output)
# ---------------------------------------------------------------------------


def test_parse_status_v2_rename_and_untracked():
    data = (
        b"# branch.oid abc123\x00# branch.head main\x00"
        b"# branch.upstream origin/main\x00# branch.ab +2 -1\x00"
        b"2 RM N... 100644 100644 100644 aaaa bbbb R100 renamed.txt\x00a.txt\x00"
        b"1 A. N... 000000 100644 100644 0000 cccc staged.txt\x00"
        b"? nl\nname.txt\x00? untracked.txt\x00"
    )
    result = parse_status_v2(data)
    branch = result["branch"]
    assert branch["head"] == "main"
    assert branch["upstream"] == "origin/main"
    assert branch["ahead"] == 2
    assert branch["behind"] == 1
    entries = result["entries"]
    assert len(entries) == 4
    rename = entries[0]
    assert rename["path"] == "renamed.txt"
    assert rename["orig_path"] == "a.txt"
    assert rename["x"] == "R" and rename["y"] == "M"
    assert entries[1]["path"] == "staged.txt"
    assert entries[1]["x"] == "A" and entries[1]["y"] == "."
    assert entries[2]["path"] == "nl\nname.txt"
    assert entries[2]["kind"] == "untracked"
    assert entries[3]["path"] == "untracked.txt"


def test_parse_status_v2_detached_and_initial():
    data = b"# branch.oid (initial)\x00# branch.head (detached from abc)\x00"
    result = parse_status_v2(data)
    assert result["branch"]["oid"] is None
    assert result["branch"]["head"] is None
    assert result["branch"]["detached"] is True
    assert result["entries"] == []


def test_parse_config_z():
    data = b"user.name\nRepo User\x00core.bare\nfalse\x00remote.origin.url\nhttps://example.com/r.git\x00"
    result = parse_config_z(data)
    assert result["user.name"] == "Repo User"
    assert result["core.bare"] == "false"
    assert result["remote.origin.url"] == "https://example.com/r.git"


def test_parse_log():
    data = (
        b"hashone\x1fTest Author\x1f1700000000\x1finitial commit\x1e\n"
        b"hashtwo\x1fTest Author\x1f1700000100\x1fsecond\x1e\n"
    )
    result = parse_log(data)
    assert len(result) == 2
    assert result[0]["hash"] == "hashone"
    assert result[0]["timestamp"] == 1700000000
    assert result[1]["subject"] == "second"


def test_parse_name_status_z():
    data = b"R100\x00a.txt\x00renamed.txt\x00A\x00staged.txt\x00M\x00f.txt\x00"
    result = parse_name_status_z(data)
    assert result[0] == {"path": "renamed.txt", "status": "R", "orig_path": "a.txt"}
    assert result[1] == {"path": "staged.txt", "status": "A", "orig_path": None}
    assert result[2] == {"path": "f.txt", "status": "M", "orig_path": None}


def test_parse_numstat_z():
    data = b"0\t0\t\x00a.txt\x00renamed.txt\x001\t0\tstaged.txt\x00-\t-\tbin.dat\x00"
    result = parse_numstat_z(data)
    assert result["renamed.txt"] == {"added": 0, "deleted": 0}
    assert result["staged.txt"] == {"added": 1, "deleted": 0}
    assert result["bin.dat"] == {"added": None, "deleted": None}


def test_mask_url():
    assert mask_url("https://token123@example.com/org/repo.git") == (
        "https://example.com/org/repo.git"
    )
    assert mask_url("https://user:pass@example.com/r.git") == "https://example.com/r.git"
    assert mask_url("https://example.com/r.git") == "https://example.com/r.git"
    assert mask_url("git@example.com:org/repo.git") == "git@example.com:org/repo.git"
    assert mask_url("/local/path.git") == "/local/path.git"


# ---------------------------------------------------------------------------
# Integration tests against a real repository
# ---------------------------------------------------------------------------


def test_summary_dirty_repo(tmp_path):
    repo = make_repo(tmp_path)
    git(repo, "config", "user.name", "Repo User")
    git(repo, "config", "shrelaytest.marker", "must-not-appear")
    git(repo, "remote", "add", "origin", "https://secret-token@example.com/org/repo.git")

    (repo / "f.txt").write_text("one\nTWO\nthree\nfour\nfive\n", encoding="utf-8")
    (repo / "staged.txt").write_text("staged\n", encoding="utf-8")
    git(repo, "add", "staged.txt")
    (repo / "untracked.txt").write_text("new\n", encoding="utf-8")

    summary = get_summary(repo)
    assert summary["branch"] == "main"
    assert summary["upstream"] is None
    assert summary["ahead"] is None
    assert summary["dirty"] is True
    assert summary["counts"] == {
        "staged": 1,
        "unstaged": 1,
        "untracked": 1,
        "conflicted": 0,
    }
    assert set(summary["changed_files"]) == {"f.txt", "staged.txt", "untracked.txt"}
    assert summary["head"]["subject"] == "initial commit"
    assert summary["recent_log"][0]["subject"] == "initial commit"
    assert summary["remotes"] == [
        {"name": "origin", "url": "https://example.com/org/repo.git"}
    ]
    assert summary["config"]["user.name"] == "Repo User"
    assert "shrelaytest.marker" not in summary["config"]


def test_summary_ahead_with_local_remote(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(origin)],
        capture_output=True,
        env=GIT_ENV,
        check=True,
    )
    (origin / "seed.txt").write_text("seed\n", encoding="utf-8")
    git(origin, "add", "-A")
    git(origin, "commit", "-qm", "seed")

    work = tmp_path / "work"
    subprocess.run(
        ["git", "clone", "-q", str(origin), str(work)],
        capture_output=True,
        env=GIT_ENV,
        check=True,
    )
    (work / "more.txt").write_text("more\n", encoding="utf-8")
    git(work, "add", "-A")
    git(work, "commit", "-qm", "second")

    summary = get_summary(work)
    assert summary["branch"] == "main"
    assert summary["upstream"] == "origin/main"
    assert summary["ahead"] == 1
    assert summary["behind"] == 0
    assert summary["dirty"] is False


def test_status_not_a_repository(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(GitError) as excinfo:
        get_status(plain)
    assert excinfo.value.code == "not_a_repository"


def test_diff_worktree_and_preview_cap(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "f.txt").write_text(
        "one\nTWO\nthree\nfour\nSIX\n", encoding="utf-8"
    )
    result = get_diff(repo, base=None, staged=False, preview_lines=12)
    assert result["total_files"] == 1
    entry = result["files"][0]
    assert entry["path"] == "f.txt"
    assert entry["status"] == "M"
    assert entry["added"] == 2
    assert entry["deleted"] == 2
    preview = entry["preview"]
    assert any(line.startswith("+") for line in preview)
    assert any(line.startswith("-") for line in preview)
    assert not any(
        line.startswith("+") and "three" in line for line in preview
    ), "context lines must not appear in the preview"

    capped = get_diff(repo, base=None, staged=False, preview_lines=2)
    assert len(capped["files"][0]["preview"]) <= 2
    assert capped["truncated"] is True


def test_diff_staged_and_base_modes(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "f.txt").write_text("one\nTWO\nthree\nfour\nfive\n", encoding="utf-8")
    assert get_diff(repo, None, True, 12)["total_files"] == 0
    git(repo, "add", "f.txt")
    staged = get_diff(repo, None, True, 12)
    assert staged["total_files"] == 1
    assert staged["files"][0]["added"] == 1
    git(repo, "commit", "-qm", "change two")
    assert get_diff(repo, None, False, 12)["total_files"] == 0
    based = get_diff(repo, "HEAD~1", False, 12)
    assert based["total_files"] == 1
    assert based["files"][0]["path"] == "f.txt"


def test_diff_binary_file(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "bin.dat").write_bytes(b"\x00\x01\x02\x03")
    git(repo, "add", "bin.dat")
    git(repo, "commit", "-qm", "add binary")
    (repo / "bin.dat").write_bytes(b"\x00\x09\x08\x07\x06")
    result = get_diff(repo, None, False, 12)
    entry = result["files"][0]
    assert entry["path"] == "bin.dat"
    assert entry["added"] is None
    assert entry["deleted"] is None


def test_diff_invalid_base(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(GitError) as excinfo:
        get_diff(repo, "-evil", False, 12)
    assert excinfo.value.code == "invalid_ref"
    with pytest.raises(GitError) as excinfo:
        get_diff(repo, "no-such-ref", False, 12)
    assert excinfo.value.code == "invalid_ref"


# ---------------------------------------------------------------------------
# HTTP-level tests
# ---------------------------------------------------------------------------


async def _with_client(tmp_path, scenario):
    manager = SessionManager(
        shell_argv=["bash", "-c"],
        max_sessions=4,
        max_output_bytes=1 << 20,
        max_total_bytes=4 << 20,
        session_ttl=300.0,
        term_grace=0.2,
    )
    app = create_app(
        manager=manager,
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


def test_http_git_endpoints(tmp_path):
    make_repo(tmp_path)

    async def scenario(client):
        resp = await client.get(
            "/git/summary", params={"path": "repo"}, headers=AUTH
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["path"] == "repo"
        assert body["branch"] == "main"
        assert body["head"]["subject"] == "initial commit"

        resp = await client.get(
            "/git/status", params={"path": "repo"}, headers=AUTH
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["branch"]["head"] == "main"
        assert body["entries"] == []

        resp = await client.get(
            "/git/diff", params={"path": "repo"}, headers=AUTH
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["total_files"] == 0

        # Not a repository
        (tmp_path / "plain").mkdir(exist_ok=True)
        resp = await client.get(
            "/git/summary", params={"path": "plain"}, headers=AUTH
        )
        assert resp.status == 400
        assert (await resp.json())["error"]["code"] == "not_a_repository"

        # Path escape
        resp = await client.get(
            "/git/summary", params={"path": ".."}, headers=AUTH
        )
        assert resp.status == 400
        assert (await resp.json())["error"]["code"] == "invalid_path"

        # Invalid query values
        resp = await client.get(
            "/git/diff",
            params={"path": "repo", "preview": "99"},
            headers=AUTH,
        )
        assert resp.status == 400
        assert (await resp.json())["error"]["code"] == "invalid_query"
        resp = await client.get(
            "/git/diff",
            params={"path": "repo", "base": "-x"},
            headers=AUTH,
        )
        assert resp.status == 400
        assert (await resp.json())["error"]["code"] == "invalid_ref"

    asyncio.run(_with_client(tmp_path, scenario))
