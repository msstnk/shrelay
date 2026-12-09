"""Security regression tests for the git query layer (cluster C).

Covered: repository-config program execution neutralised at the
runner level (fsmonitor, signature verification), the runner
timeout holding when a descendant keeps the stdout pipe open,
read-only queries not writing the index, environment scrubbing,
repository pinning, config include handling, URL masking, and
parser failure mapping.
"""
import os
import subprocess
import time
from pathlib import Path

import pytest

from shrelay import gitops
from shrelay.gitops import (
    GitError,
    _run_git,
    get_status,
    get_summary,
    mask_url,
)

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


def make_repo_at(repo: Path) -> Path:
    repo.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(repo)],
        capture_output=True,
        env=GIT_ENV,
        check=True,
    )
    (repo / "f.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "initial commit")
    return repo


# ---------------------------------------------------------------------------
# Runner invocation: base argv and environment
# ---------------------------------------------------------------------------


class _FakeStream:
    def __init__(self, data: bytes = b"") -> None:
        self._data = data
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        if self._pos >= len(self._data):
            return b""
        chunk = self._data[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk


class _FakeProc:
    def __init__(self, argv: list[str], env: dict[str, str]) -> None:
        self.argv = argv
        self.env = env
        self.stdout = _FakeStream(b"ok\n")
        self.stderr = _FakeStream()
        self.returncode = 0

    def kill(self) -> None:
        pass

    def wait(self) -> int:
        return self.returncode


def _capture_run(monkeypatch: pytest.MonkeyPatch) -> dict:
    captured: dict = {}

    def fake_popen(argv: list[str], **kwargs: object) -> _FakeProc:
        proc = _FakeProc(argv, kwargs["env"])  # type: ignore[arg-type]
        captured["proc"] = proc
        return proc

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    _run_git(Path("/nonexistent-repo"), ["status", "--porcelain=v2"])
    return captured


def test_run_git_base_argv_neutralises_repo_config(monkeypatch):
    proc = _capture_run(monkeypatch)["proc"]
    argv = proc.argv
    assert argv[0] == "git"
    head = argv[: argv.index("-C")]
    assert "--no-optional-locks" in head
    overrides = {
        argv[i + 1] for i, item in enumerate(argv[:-1]) if item == "-c"
    }
    assert "core.fsmonitor=false" in overrides
    assert "log.showSignature=false" in overrides


def test_run_git_env_is_scrubbed(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", "/home/tester")
    monkeypatch.setenv("GIT_DIR", "/somewhere/else")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.fsmonitor")
    monkeypatch.setenv("LD_PRELOAD", "/tmp/evil.so")
    monkeypatch.setenv("SOME_UNRELATED_VAR", "x")
    proc = _capture_run(monkeypatch)["proc"]
    env = proc.env
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["HOME"] == "/home/tester"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["LC_ALL"] == "C"
    for key in (
        "GIT_DIR",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_KEY_0",
        "LD_PRELOAD",
        "SOME_UNRELATED_VAR",
    ):
        assert key not in env, key


# ---------------------------------------------------------------------------
# Repository-config program execution (real repositories)
# ---------------------------------------------------------------------------


def test_status_does_not_run_fsmonitor(tmp_path):
    repo = make_repo_at(tmp_path / "repo")
    marker = tmp_path / "fsm_ran"
    script = tmp_path / "fsm.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    script.chmod(0o755)
    git(repo, "config", "core.fsmonitor", str(script))
    get_status(repo)
    assert not marker.exists(), "git status executed the repo's fsmonitor program"


def test_summary_does_not_run_gpg_program(tmp_path):
    repo = make_repo_at(tmp_path / "repo")
    marker = tmp_path / "gpg_ran"
    script = tmp_path / "fakegpg.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    script.chmod(0o755)
    tree = (
        subprocess.run(
            ["git", "-C", str(repo), "write-tree"],
            capture_output=True,
            env=GIT_ENV,
            check=True,
        )
        .stdout.decode()
        .strip()
    )
    commit_obj = (
        f"tree {tree}\n"
        "author Test Author <test@example.com> 1700000000 +0000\n"
        "committer Test Author <test@example.com> 1700000000 +0000\n"
        "gpgsig -----BEGIN PGP SIGNATURE-----\n"
        " \n"
        " fake\n"
        " -----END PGP SIGNATURE-----\n"
        "\n"
        "signed commit\n"
    )
    commit = (
        subprocess.run(
            ["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
            input=commit_obj.encode(),
            capture_output=True,
            env=GIT_ENV,
            check=True,
        )
        .stdout.decode()
        .strip()
    )
    git(repo, "update-ref", "refs/heads/main", commit)
    git(repo, "config", "log.showSignature", "true")
    git(repo, "config", "gpg.program", str(script))
    summary = get_summary(repo)
    assert summary["recent_log"][0]["subject"] == "signed commit"
    assert not marker.exists(), "git log executed the repo's gpg program"


def test_read_only_queries_do_not_write_the_index(tmp_path):
    repo = make_repo_at(tmp_path / "repo")
    index = repo / ".git" / "index"
    # Make the tracked file's stat data stale so that a status with
    # optional locks would refresh (rewrite) the index.
    target = repo / "f.txt"
    stat = target.stat()
    os.utime(target, (stat.st_atime, stat.st_mtime + 5))
    before = index.stat().st_mtime_ns
    get_status(repo)
    assert index.stat().st_mtime_ns == before


def test_summary_does_not_follow_config_includes(tmp_path):
    repo = make_repo_at(tmp_path / "repo")
    included = tmp_path / "included.gitconfig"
    included.write_text("[user]\n\tname = Included Marker Name\n", encoding="utf-8")
    git(repo, "config", "include.path", str(included))
    summary = get_summary(repo)
    assert summary["config"].get("user.name") != "Included Marker Name"


# ---------------------------------------------------------------------------
# Repository pinning
# ---------------------------------------------------------------------------


def test_repo_with_external_gitdir_pointer_refused(tmp_path):
    real = make_repo_at(tmp_path / "real")
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / ".git").write_text(f"gitdir: {real}/.git\n", encoding="utf-8")
    with pytest.raises(GitError) as excinfo:
        get_status(fake)
    assert excinfo.value.code == "not_a_repository"


def test_status_from_repo_subdirectory_still_works(tmp_path):
    repo = make_repo_at(tmp_path / "repo")
    sub = repo / "sub" / "deep"
    sub.mkdir(parents=True)
    result = get_status(sub)
    assert result["branch"]["head"] == "main"


# ---------------------------------------------------------------------------
# Runner timeout with a pipe-holding descendant
# ---------------------------------------------------------------------------


def test_run_git_timeout_despite_pipe_holding_descendant(tmp_path, monkeypatch):
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    fake_git = fakebin / "git"
    # The "git" process exits at once, but a background descendant
    # inherits the stdout pipe and holds it open for 8 s.
    fake_git.write_text("#!/bin/sh\nsleep 8 >&1 &\nexit 0\n", encoding="utf-8")
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fakebin}:{os.environ['PATH']}")
    monkeypatch.setattr(gitops, "GIT_TIMEOUT_SEC", 1.0)
    start = time.monotonic()
    with pytest.raises(GitError) as excinfo:
        _run_git(tmp_path, ["status"])
    elapsed = time.monotonic() - start
    assert excinfo.value.code == "git_failed"
    assert elapsed < 4.0


# ---------------------------------------------------------------------------
# mask_url and parser failure mapping
# ---------------------------------------------------------------------------


def test_mask_url_strips_query_and_fragment():
    assert (
        mask_url("https://example.com/r.git?access_token=secret")
        == "https://example.com/r.git"
    )
    assert (
        mask_url("https://user:pass@example.com/r.git?token=x#frag")
        == "https://example.com/r.git"
    )
    assert mask_url("https://example.com/r.git#section") == "https://example.com/r.git"


def test_malformed_status_record_maps_to_git_error(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    # A "1" record whose XY field is empty: parts[1][0] raises
    # IndexError in the parser.
    malformed = b"1  N... 100644 100644 100644 aaaa bbbb p.txt\x00"

    def fake_run_git(path: Path, args: list[str]) -> bytes:
        if "--show-toplevel" in args:
            return f"{repo}\n{repo}/.git\n".encode()
        if "--is-inside-work-tree" in args:
            return b"true"
        if args[0] == "status":
            return malformed
        raise AssertionError(f"unexpected git call: {args}")

    monkeypatch.setattr(gitops, "_run_git", fake_run_git)
    with pytest.raises(GitError) as excinfo:
        get_status(repo)
    assert excinfo.value.code == "git_failed"
