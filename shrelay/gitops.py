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


def _run_git(repo: Path, args: list[str]) -> bytes:
    """Run git and return stdout, with a timeout and an output cap.

    stdout is read incrementally and the process is killed once the
    captured output passes GIT_OUTPUT_CAP_BYTES, so a pathological
    repository cannot make the daemon buffer unbounded output.
    stderr is drained concurrently (keeping only the first bytes,
    which are all the error path needs) so the child never blocks
    on a full stderr pipe.
    """
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    try:
        proc = subprocess.Popen(
            ["git", "-C", str(repo), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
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

    state = {"timed_out": False, "exceeded": False}

    def _timeout_kill() -> None:
        state["timed_out"] = True
        proc.kill()

    timer = threading.Timer(GIT_TIMEOUT_SEC, _timeout_kill)
    timer.start()
    chunks: list[bytes] = []
    total = 0
    try:
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > GIT_OUTPUT_CAP_BYTES:
                state["exceeded"] = True
                proc.kill()
                break
            chunks.append(chunk)
        proc.wait()
    finally:
        timer.cancel()
    stderr_thread.join(timeout=2.0)

    if state["exceeded"]:
        raise GitError(
            "git_failed",
            f"git {args[0]} output exceeded {GIT_OUTPUT_CAP_BYTES} bytes",
        )
    if state["timed_out"]:
        raise GitError("git_failed", "git command timed out")
    if proc.returncode != 0:
        stderr = bytes(stderr_buf).decode("utf-8", errors="replace").strip()
        first = stderr.split("\n")[0] if stderr else "unknown error"
        raise GitError("git_failed", f"git {args[0]} failed: {first}")
    return b"".join(chunks)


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
    """Strip userinfo (possible credentials) from a scheme URL."""
    if "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    authority, slash, tail = rest.partition("/")
    if "@" in authority:
        authority = authority.rsplit("@", 1)[1]
    return scheme + "://" + authority + (slash + tail if slash else "")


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
    except ValueError as exc:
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
    except ValueError as exc:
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
        config_map = parse_config_z(_run_git(repo, ["config", "--list", "-z"]))
    except ValueError as exc:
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
    except ValueError as exc:
        raise GitError("git_failed", f"unexpected git diff output: {exc}") from exc

    previews: dict[str, list[str]] = {}
    preview_truncated = False
    if preview_lines > 0 and name_status:
        patch = _run_git(repo, [*mode, "--no-color", "-U0"])
        try:
            previews, preview_truncated = parse_patch_previews(
                patch, preview_lines, DIFF_PREVIEW_TOTAL_CAP
            )
        except ValueError as exc:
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
