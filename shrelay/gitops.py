"""Read-only git queries built on git's machine-readable formats.

All parsing uses the stable porcelain / -z formats, never the
human-readable output. Structured data (names, counts, statuses)
comes only from those formats; the unified patch text is used
solely for the display preview in diff responses, so a preview
parsing quirk can never corrupt the structured data.
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Any, Optional

GIT_TIMEOUT_SEC = 10.0
GIT_OUTPUT_CAP_BYTES = 32 * 1024 * 1024
_STDERR_KEEP_BYTES = 65536
SUMMARY_LOG_COUNT = 5
SUMMARY_FILES_CAP = 20
DIFF_FILES_CAP = 50
DIFF_PREVIEW_TOTAL_CAP = 200
PREVIEW_LINE_CAP = 200
SUBJECT_CAP = 120

CONFIG_ALLOWLIST = ("user.name", "user.email", "init.defaultbranch")

_LOG_FORMAT = "--format=%H%x1f%an%x1f%at%x1f%s%x1e"
_DIFF_GIT_RE = re.compile(r"^diff --git a/(.*) b/(.*)$")


class GitError(Exception):
    """A git failure carrying a stable API error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# Global options applied to every git invocation. The -c overrides
# neutralise repository configuration that would otherwise make a
# read-only query execute programs supplied by the repository
# itself: a filesystem-monitor program (consulted by status and
# worktree diff) and a signature-verification program (consulted
# by log). --no-optional-locks keeps read-only queries from taking
# optional locks, which is what makes status refresh and write
# the index.
_BASE_GIT_ARGS = [
    "--no-optional-locks",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "log.showSignature=false",
]

# The only environment variables a git child may inherit. Anything
# else -- in particular every GIT_* and LD_* variable -- is
# dropped, so the daemon's own environment cannot redirect the
# child to a different repository or configuration.
_ENV_ALLOWLIST = ("PATH", "HOME", "TMPDIR", "LANG")
_ENV_ALLOWLIST_PREFIXES = ("LC_",)


def _git_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key in _ENV_ALLOWLIST or key.startswith(_ENV_ALLOWLIST_PREFIXES)
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    return env


def _run_git(repo: Path, args: list[str]) -> bytes:
    """Run git and return stdout, with a timeout and an output cap.

    stdout is read incrementally on a worker thread and the process
    is killed once the captured output passes GIT_OUTPUT_CAP_BYTES,
    so a pathological repository cannot make the daemon buffer
    unbounded output. stderr is drained concurrently (keeping only
    the first bytes, which are all the error path needs) so the
    child never blocks on a full stderr pipe.

    The caller waits for the reader thread with the timeout as its
    deadline instead of reading the pipe itself. A descendant of
    the git process can inherit the stdout pipe and postpone EOF
    indefinitely; the deadline must hold even then. On timeout the
    process is killed and GitError is raised without waiting for
    the reader -- the stranded daemon thread exits whenever the
    pipe finally closes, and it only ever touches its own result
    dict.
    """
    try:
        proc = subprocess.Popen(
            ["git", *_BASE_GIT_ARGS, "-C", str(repo), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_git_env(),
        )
    except OSError as exc:
        raise GitError("git_failed", f"failed to run git: {exc}") from exc

    stderr_buf = bytearray()

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        try:
            while True:
                chunk = proc.stderr.read(65536)
                if not chunk:
                    break
                if len(stderr_buf) < _STDERR_KEEP_BYTES:
                    stderr_buf.extend(chunk[: _STDERR_KEEP_BYTES - len(stderr_buf)])
        except OSError:
            pass

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    result: dict[str, Any] = {
        "chunks": [],
        "total": 0,
        "exceeded": False,
        "error": None,
    }

    def _read_stdout() -> None:
        assert proc.stdout is not None
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                result["total"] += len(chunk)
                if result["total"] > GIT_OUTPUT_CAP_BYTES:
                    result["exceeded"] = True
                    proc.kill()
                    break
                result["chunks"].append(chunk)
        except OSError as exc:
            result["error"] = exc

    reader_thread = threading.Thread(target=_read_stdout, daemon=True)
    reader_thread.start()
    reader_thread.join(GIT_TIMEOUT_SEC)
    if reader_thread.is_alive():
        proc.kill()
        raise GitError("git_failed", "git command timed out")
    if result["error"] is not None:
        proc.kill()
    proc.wait()
    stderr_thread.join(timeout=2.0)

    if result["exceeded"]:
        raise GitError(
            "git_failed",
            f"git {args[0]} output exceeded {GIT_OUTPUT_CAP_BYTES} bytes",
        )
    if result["error"] is not None:
        raise GitError(
            "git_failed", f"failed to read git output: {result['error']}"
        ) from result["error"]
    if proc.returncode != 0:
        stderr = bytes(stderr_buf).decode("utf-8", errors="replace").strip()
        first = stderr.split("\n")[0] if stderr else "unknown error"
        raise GitError("git_failed", f"git {args[0]} failed: {first}")
    return b"".join(result["chunks"])


def ensure_repo(repo: Path) -> None:
    if not repo.is_dir():
        raise GitError("not_a_repository", "path is not a directory")
    try:
        out = _run_git(repo, ["rev-parse", "--is-inside-work-tree"])
    except GitError:
        raise GitError(
            "not_a_repository", "path is not inside a git work tree"
        ) from None
    if out.strip() != b"true":
        raise GitError("not_a_repository", "path is not inside a git work tree")
    _ensure_repo_pinned(repo)


def _ensure_repo_pinned(repo: Path) -> None:
    """Refuse a repository whose git directory is outside its work tree.

    Git, not the caller, decides which repository a path belongs
    to: a `.git` file can point at a git directory anywhere on
    disk, and discovery can climb to an ancestor repository. The
    queries in this module must describe the repository the caller
    addressed, so the discovered work-tree root must contain the
    addressed path, and the discovered git directory must lie
    inside that work tree (its `.git`, in the normal layout). That
    accepts the normal layout and any subdirectory of a repository,
    and refuses a planted `.git` pointer, a separate git directory,
    and a linked work tree whose main repository is elsewhere.
    """
    try:
        out = _run_git(
            repo, ["rev-parse", "--show-toplevel", "--absolute-git-dir"]
        )
    except GitError:
        raise GitError(
            "not_a_repository", "could not resolve the repository location"
        ) from None
    lines = _decode(out).splitlines()
    if len(lines) != 2:
        raise GitError(
            "not_a_repository", "could not resolve the repository location"
        )
    toplevel = Path(lines[0]).resolve()
    gitdir = Path(lines[1]).resolve()
    resolved = repo.resolve()
    if resolved != toplevel and not resolved.is_relative_to(toplevel):
        raise GitError(
            "not_a_repository", "path is outside the repository work tree"
        )
    if not gitdir.is_relative_to(toplevel):
        raise GitError(
            "not_a_repository",
            "repository git directory is outside its work tree",
        )


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Parsers for the machine-readable formats
# ---------------------------------------------------------------------------


def parse_status_v2(data: bytes) -> dict[str, Any]:
    """Parse `git status --porcelain=v2 -z --branch` output."""
    records = _decode(data).split("\x00")
    branch: dict[str, Any] = {
        "oid": None,
        "head": None,
        "detached": False,
        "upstream": None,
        "ahead": None,
        "behind": None,
    }
    entries: list[dict[str, Any]] = []
    i = 0
    while i < len(records):
        record = records[i]
        i += 1
        if record == "":
            continue
        if record.startswith("# branch.oid "):
            value = record[len("# branch.oid "):]
            branch["oid"] = None if value == "(initial)" else value
        elif record.startswith("# branch.head "):
            value = record[len("# branch.head "):]
            if value.startswith("("):
                branch["detached"] = True
            else:
                branch["head"] = value
        elif record.startswith("# branch.upstream "):
            branch["upstream"] = record[len("# branch.upstream "):]
        elif record.startswith("# branch.ab "):
            match = re.match(r"# branch\.ab \+(\d+) -(\d+)$", record)
            if match:
                branch["ahead"] = int(match.group(1))
                branch["behind"] = int(match.group(2))
        elif record.startswith("1 "):
            parts = record.split(" ", 8)
            if len(parts) == 9:
                entries.append(
                    {
                        "x": parts[1][0],
                        "y": parts[1][1],
                        "path": parts[8],
                        "orig_path": None,
                        "kind": "changed",
                    }
                )
        elif record.startswith("2 "):
            parts = record.split(" ", 9)
            orig = records[i] if i < len(records) else ""
            i += 1
            if len(parts) == 10:
                entries.append(
                    {
                        "x": parts[1][0],
                        "y": parts[1][1],
                        "path": parts[9],
                        "orig_path": orig,
                        "kind": "changed",
                    }
                )
        elif record.startswith("u "):
            parts = record.split(" ", 10)
            if len(parts) == 11:
                entries.append(
                    {
                        "x": parts[1][0],
                        "y": parts[1][1],
                        "path": parts[10],
                        "orig_path": None,
                        "kind": "unmerged",
                    }
                )
        elif record.startswith("? "):
            entries.append(
                {
                    "x": "?",
                    "y": "?",
                    "path": record[2:],
                    "orig_path": None,
                    "kind": "untracked",
                }
            )
        # "! " (ignored) records are never requested.
    return {"branch": branch, "entries": entries}


def parse_log(data: bytes) -> list[dict[str, Any]]:
    """Parse the custom -z-style log format used by this module."""
    entries: list[dict[str, Any]] = []
    for chunk in _decode(data).split("\x1e"):
        chunk = chunk.strip("\n")
        if not chunk:
            continue
        parts = chunk.split("\x1f")
        if len(parts) != 4:
            continue
        hash_, author, at, subject = parts
        try:
            timestamp = int(at)
        except ValueError:
            continue
        entries.append(
            {
                "hash": hash_,
                "author": author,
                "timestamp": timestamp,
                "subject": subject,
            }
        )
    return entries


def parse_config_z(data: bytes) -> dict[str, str]:
    """Parse `git config --list -z` output (key\\nvalue, NUL-terminated)."""
    result: dict[str, str] = {}
    for entry in _decode(data).split("\x00"):
        if not entry:
            continue
        key, sep, value = entry.partition("\n")
        result[key] = value if sep else ""
    return result


def parse_name_status_z(data: bytes) -> list[dict[str, Any]]:
    """Parse `git diff --name-status -z` output."""
    records = _decode(data).split("\x00")
    files: list[dict[str, Any]] = []
    i = 0
    while i < len(records):
        status = records[i]
        i += 1
        if status == "":
            continue
        letter = status[0]
        if letter in ("R", "C"):
            orig = records[i] if i < len(records) else ""
            new = records[i + 1] if i + 1 < len(records) else ""
            i += 2
            files.append({"path": new, "status": letter, "orig_path": orig})
        else:
            path = records[i] if i < len(records) else ""
            i += 1
            files.append({"path": path, "status": letter, "orig_path": None})
    return files


def parse_numstat_z(data: bytes) -> dict[str, dict[str, Optional[int]]]:
    """Parse `git diff --numstat -z` output, keyed by (new) path."""
    records = _decode(data).split("\x00")
    result: dict[str, dict[str, Optional[int]]] = {}
    i = 0
    while i < len(records):
        record = records[i]
        i += 1
        if record == "":
            continue
        parts = record.split("\t")
        if len(parts) != 3:
            continue
        added_raw, deleted_raw, path = parts
        if path == "":
            # Rename: orig and new paths follow as separate records.
            i += 1  # skip orig
            path = records[i] if i < len(records) else ""
            i += 1
        result[path] = {
            "added": None if added_raw == "-" else int(added_raw),
            "deleted": None if deleted_raw == "-" else int(deleted_raw),
        }
    return result


def mask_url(url: str) -> str:
    """Strip credentials from a scheme URL.

    Userinfo may carry a password or token, and credentials can
    also ride in the query string or fragment, so all three are
    removed.
    """
    if "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    authority, slash, tail = rest.partition("/")
    if "@" in authority:
        authority = authority.rsplit("@", 1)[1]
    masked = scheme + "://" + authority + (slash + tail if slash else "")
    return masked.split("?", 1)[0].split("#", 1)[0]


def parse_patch_previews(
    data: bytes, per_file: int, total_cap: int
) -> tuple[dict[str, list[str]], bool]:
    """Extract +/- preview lines per file from unified patch text.

    Display-only: the b/ path from the `diff --git` line is used as
    the key on a best-effort basis. Returns (previews, truncated).
    """
    previews: dict[str, list[str]] = {}
    total = 0
    truncated = False
    current: Optional[str] = None
    for line in _decode(data).split("\n"):
        match = _DIFF_GIT_RE.match(line)
        if match:
            key: str = match.group(2)
            current = key
            previews.setdefault(key, [])
            continue
        if current is None:
            continue
        is_hunk = line.startswith("@@")
        is_change = (
            line.startswith("+") and not line.startswith("+++")
        ) or (line.startswith("-") and not line.startswith("---"))
        if not (is_hunk or is_change):
            continue
        lines = previews[current]
        if len(lines) >= per_file or total >= total_cap:
            truncated = True
            continue
        lines.append(line[:PREVIEW_LINE_CAP])
        total += 1
    return previews, truncated


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


def get_status(repo: Path) -> dict[str, Any]:
    ensure_repo(repo)
    try:
        return parse_status_v2(
            _run_git(repo, ["status", "--porcelain=v2", "-z", "--branch"])
        )
    except (ValueError, IndexError) as exc:
        raise GitError("git_failed", f"unexpected git status output: {exc}") from exc


def _try_log(repo: Path, limit: int) -> list[dict[str, Any]]:
    try:
        return parse_log(_run_git(repo, ["log", f"-{limit}", _LOG_FORMAT]))
    except GitError:
        return []


def _short_entry(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "hash": entry["hash"][:7],
        "subject": entry["subject"][:SUBJECT_CAP],
        "author": entry["author"],
        "timestamp": entry["timestamp"],
    }


def get_summary(repo: Path) -> dict[str, Any]:
    ensure_repo(repo)
    try:
        status = parse_status_v2(
            _run_git(repo, ["status", "--porcelain=v2", "-z", "--branch"])
        )
    except (ValueError, IndexError) as exc:
        raise GitError("git_failed", f"unexpected git status output: {exc}") from exc
    branch = status["branch"]
    entries = status["entries"]

    counts = {"staged": 0, "unstaged": 0, "untracked": 0, "conflicted": 0}
    for entry in entries:
        if entry["kind"] == "untracked":
            counts["untracked"] += 1
        elif entry["kind"] == "unmerged":
            counts["conflicted"] += 1
        else:
            if entry["x"] not in (".", " "):
                counts["staged"] += 1
            if entry["y"] not in (".", " "):
                counts["unstaged"] += 1

    changed = [entry["path"] for entry in entries]

    try:
        # --no-includes: a repository must not make this query read
        # other files through include.path directives.
        config_map = parse_config_z(
            _run_git(repo, ["config", "--list", "-z", "--no-includes"])
        )
    except (ValueError, IndexError) as exc:
        raise GitError("git_failed", f"unexpected git config output: {exc}") from exc
    config_out: dict[str, str] = {}
    for key in CONFIG_ALLOWLIST:
        if key in config_map:
            config_out[key] = config_map[key]
    head_name = branch["head"]
    if head_name:
        for suffix in ("remote", "merge"):
            wanted = f"branch.{head_name}.{suffix}".lower()
            for key, value in config_map.items():
                if key.lower() == wanted:
                    config_out[f"branch.{head_name}.{suffix}"] = value

    remotes: list[dict[str, str]] = []
    for key, value in config_map.items():
        if key.startswith("remote.") and key.endswith(".url"):
            name = key[len("remote."):-len(".url")]
            remotes.append({"name": name, "url": mask_url(value)})
    remotes.sort(key=lambda item: item["name"])

    log = _try_log(repo, SUMMARY_LOG_COUNT)
    head: Optional[dict[str, Any]] = None
    if log:
        first = log[0]
        head = {
            "hash": first["hash"],
            "short": first["hash"][:7],
            "subject": first["subject"][:SUBJECT_CAP],
            "author": first["author"],
            "timestamp": first["timestamp"],
        }

    return {
        "branch": branch["head"],
        "detached": branch["detached"],
        "upstream": branch["upstream"],
        "ahead": branch["ahead"],
        "behind": branch["behind"],
        "head": head,
        "dirty": len(entries) > 0,
        "counts": counts,
        "changed_files": changed[:SUMMARY_FILES_CAP],
        "changed_files_truncated": len(changed) > SUMMARY_FILES_CAP,
        "remotes": remotes,
        "config": config_out,
        "recent_log": [_short_entry(entry) for entry in log],
    }


def _validate_base(repo: Path, base: str) -> None:
    if base.startswith("-"):
        raise GitError("invalid_ref", "base must not start with '-'")
    try:
        _run_git(repo, ["rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"])
    except GitError:
        raise GitError("invalid_ref", f"unknown ref: {base}") from None


def _validate_repo_file(file: str) -> None:
    if (
        not file
        or file.startswith(("-", "/"))
        or "\x00" in file
        or any(part in ("", "..") for part in file.split("/"))
    ):
        raise GitError(
            "invalid_file", "file must be a repository-relative path"
        )


def get_show(repo: Path, ref: str, file: str) -> dict[str, Any]:
    """Return the content of one file at a ref (read-only)."""
    ensure_repo(repo)
    _validate_base(repo, ref)
    _validate_repo_file(file)
    spec = f"{ref}:{file}"
    try:
        obj_type = _run_git(repo, ["cat-file", "-t", spec]).strip()
    except GitError:
        raise GitError(
            "not_found", f"no such path at {ref}: {file}"
        ) from None
    if obj_type != b"blob":
        raise GitError("not_a_file", f"path is not a file at {ref}: {file}")
    content = _run_git(repo, ["cat-file", "blob", spec])
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        raise GitError(
            "binary_content", f"file content is not valid UTF-8: {file}"
        ) from None
    return {"ref": ref, "file": file, "size": len(content), "content": text}


def get_diff_file(
    repo: Path, base: Optional[str], staged: bool, file: str
) -> dict[str, Any]:
    """Return the complete patch for one file, without preview caps."""
    ensure_repo(repo)
    _validate_repo_file(file)
    mode: list[str] = ["diff", "--no-textconv", "--no-ext-diff", "--no-color"]
    if staged:
        mode.append("--cached")
    if base is not None:
        _validate_base(repo, base)
        mode.append(base)
    patch = _run_git(repo, [*mode, "--", file])
    return {
        "base": base,
        "staged": staged,
        "file": file,
        "patch": _decode(patch),
    }


def get_diff(
    repo: Path,
    base: Optional[str],
    staged: bool,
    preview_lines: int,
) -> dict[str, Any]:
    ensure_repo(repo)
    # --no-textconv / --no-ext-diff: a repository must not be able to
    # make this read-only query execute commands from its own config
    # (diff.<driver>.textconv, diff.external).
    mode: list[str] = ["diff", "--no-textconv", "--no-ext-diff"]
    if staged:
        mode.append("--cached")
    if base is not None:
        _validate_base(repo, base)
        mode.append(base)

    try:
        name_status = parse_name_status_z(
            _run_git(repo, [*mode, "--name-status", "-z"])
        )
        numstat = parse_numstat_z(_run_git(repo, [*mode, "--numstat", "-z"]))
    except (ValueError, IndexError) as exc:
        raise GitError("git_failed", f"unexpected git diff output: {exc}") from exc

    previews: dict[str, list[str]] = {}
    preview_truncated = False
    if preview_lines > 0 and name_status:
        patch = _run_git(repo, [*mode, "--no-color", "-U0"])
        try:
            previews, preview_truncated = parse_patch_previews(
                patch, preview_lines, DIFF_PREVIEW_TOTAL_CAP
            )
        except (ValueError, IndexError) as exc:
            raise GitError(
                "git_failed", f"unexpected git diff output: {exc}"
            ) from exc

    files: list[dict[str, Any]] = []
    for item in name_status[:DIFF_FILES_CAP]:
        stats = numstat.get(item["path"], {"added": None, "deleted": None})
        files.append(
            {
                "path": item["path"],
                "status": item["status"],
                "orig_path": item["orig_path"],
                "added": stats["added"],
                "deleted": stats["deleted"],
                "preview": previews.get(item["path"], []),
            }
        )

    return {
        "base": base,
        "staged": staged,
        "files": files,
        "total_files": len(name_status),
        "truncated": len(name_status) > DIFF_FILES_CAP or preview_truncated,
    }
