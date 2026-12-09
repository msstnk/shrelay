"""Strict unified-diff application for POST /patch."""
from __future__ import annotations

import re
from typing import Any, Optional


class PatchError(Exception):
    """A unified diff is malformed (invalid_diff) or does not apply (patch_conflict)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _is_sha256_hex(value: str) -> bool:
    return len(value) == 64 and all(
        c in "0123456789abcdefABCDEF" for c in value
    )


_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:\s.*)?$")

_NO_NEWLINE_MARKER = "\\ No newline at end of file"


def _split_text_lines(text: str) -> tuple[list[str], bool]:
    """Split text into lines without terminators plus a trailing-newline flag."""
    if text == "":
        return [], True
    ends_with_newline = text.endswith("\n")
    lines = text.split("\n")
    if ends_with_newline:
        lines.pop()
    return lines, ends_with_newline


def _join_text_lines(lines: list[str], ends_with_newline: bool) -> str:
    if not lines:
        return ""
    text = "\n".join(lines)
    if ends_with_newline:
        text += "\n"
    return text


def _header_path(raw: str, prefix: str) -> str:
    """Extract the file name from a --- / +++ header line body.

    A trailing tab-separated timestamp is dropped, and the
    conventional git prefix (`a/` or `b/`) is stripped.
    """
    name = raw.split("\t")[0].strip()
    if name.startswith(prefix):
        name = name[len(prefix):]
    return name


def apply_unified_diff(
    file_text: str, diff_text: str, expected_path: Optional[str] = None
) -> tuple[str, dict[str, int]]:
    """Apply a single-file unified diff to file_text with exact context matching.

    No fuzz and no offset search: every context and removed line must match
    the file at the position stated by the hunk header, adjusted only by the
    line delta of earlier hunks. The "\\ No newline at end of file" marker is
    honoured and is only accepted where a hunk touches end of file.
    When the diff carries --- / +++ header lines, the file names in
    them (after stripping the conventional a/ and b/ prefixes) must
    agree with each other and, when expected_path is given, with it;
    a mismatch is invalid_diff.
    Raises PatchError on any problem. Returns (new_text, stats) where stats
    has hunks / lines_added / lines_removed counts.
    """
    lines, ends_with_newline = _split_text_lines(file_text)

    diff_lines = diff_text.split("\n")
    if diff_lines and diff_lines[-1] == "":
        diff_lines.pop()

    # --- Header scan: only preamble lines up to the first hunk. ---
    i = 0
    n = len(diff_lines)
    saw_diff_git = False
    saw_minus_header = False
    saw_plus_header = False
    old_header_path: Optional[str] = None
    new_header_path: Optional[str] = None
    while i < n and not diff_lines[i].startswith("@@"):
        line = diff_lines[i]
        if line.startswith("diff --git "):
            if saw_diff_git:
                raise PatchError(
                    "invalid_diff", "multiple file sections are not supported"
                )
            saw_diff_git = True
        elif line.startswith("--- "):
            if saw_minus_header:
                raise PatchError(
                    "invalid_diff", "multiple file sections are not supported"
                )
            if line[4:].strip() == "/dev/null":
                raise PatchError(
                    "invalid_diff",
                    "file creation via patch is not supported; use PUT /file",
                )
            old_header_path = _header_path(line[4:], "a/")
            saw_minus_header = True
        elif line.startswith("+++ "):
            if saw_plus_header:
                raise PatchError(
                    "invalid_diff", "multiple file sections are not supported"
                )
            if _header_path(line[4:], "b/") == "/dev/null":
                raise PatchError(
                    "invalid_diff",
                    "file deletion via patch is not supported",
                )
            new_header_path = _header_path(line[4:], "b/")
            saw_plus_header = True
        elif line.startswith("index "):
            pass
        else:
            raise PatchError(
                "invalid_diff", f"unexpected line before first hunk: {line!r}"
            )
        i += 1

    if i >= n:
        raise PatchError("invalid_diff", "diff contains no hunks")

    if (
        old_header_path is not None
        and new_header_path is not None
        and old_header_path != new_header_path
    ):
        raise PatchError(
            "invalid_diff",
            f"diff header paths disagree: {old_header_path!r} vs "
            f"{new_header_path!r}",
        )
    if expected_path is not None:
        for header_path in (old_header_path, new_header_path):
            if header_path is not None and header_path != expected_path:
                raise PatchError(
                    "invalid_diff",
                    f"diff header path {header_path!r} does not match "
                    f"path {expected_path!r}",
                )

    # --- Parse hunks. ---
    hunks: list[dict[str, Any]] = []
    total_added = 0
    total_removed = 0
    while i < n:
        header = diff_lines[i]
        m = _HUNK_HEADER_RE.match(header)
        if m is None:
            raise PatchError(
                "invalid_diff", f"expected hunk header, got: {header!r}"
            )
        old_start = int(m.group(1))
        old_count = int(m.group(2)) if m.group(2) is not None else 1
        new_count = int(m.group(4)) if m.group(4) is not None else 1
        i += 1

        old_block: list[str] = []
        new_block: list[str] = []
        hunk_added = 0
        hunk_removed = 0
        old_marker = False
        new_marker = False
        marker_closed: Optional[str] = None  # None | "old" | "sealed"
        last_side: Optional[str] = None  # "old" | "new" | "both"

        def _apply_marker() -> None:
            nonlocal old_marker, new_marker, marker_closed
            if last_side is None:
                raise PatchError(
                    "invalid_diff",
                    "'\\ No newline' marker without a preceding line",
                )
            if last_side in ("old", "both"):
                old_marker = True
            if last_side in ("new", "both"):
                new_marker = True
            # After an old-side-only marker, '+' lines may still follow.
            # Any other marker seals the hunk body.
            marker_closed = "old" if last_side == "old" else "sealed"

        while len(old_block) < old_count or len(new_block) < new_count:
            if i >= n:
                raise PatchError("invalid_diff", "hunk body is truncated")
            body = diff_lines[i]
            if body == "":
                raise PatchError("invalid_diff", "empty line inside hunk body")
            tag = body[0]
            content = body[1:]
            if tag == "\\":
                if body != _NO_NEWLINE_MARKER:
                    raise PatchError(
                        "invalid_diff",
                        f"unexpected line inside hunk body: {body!r}",
                    )
                _apply_marker()
                i += 1
                continue
            if marker_closed == "sealed":
                raise PatchError(
                    "invalid_diff", "content lines after '\\ No newline' marker"
                )
            if marker_closed == "old" and tag in (" ", "-"):
                raise PatchError(
                    "invalid_diff",
                    "old-side lines after '\\ No newline' marker",
                )
            if tag == " ":
                old_block.append(content)
                new_block.append(content)
                last_side = "both"
            elif tag == "-":
                old_block.append(content)
                hunk_removed += 1
                last_side = "old"
            elif tag == "+":
                new_block.append(content)
                hunk_added += 1
                last_side = "new"
            else:
                raise PatchError(
                    "invalid_diff", f"unexpected line inside hunk body: {body!r}"
                )
            i += 1

        # A marker for the final body line arrives after the counts are met.
        if i < n and diff_lines[i].startswith("\\"):
            if diff_lines[i] != _NO_NEWLINE_MARKER:
                raise PatchError(
                    "invalid_diff",
                    f"unexpected line after hunk body: {diff_lines[i]!r}",
                )
            _apply_marker()
            i += 1

        if len(old_block) != old_count or len(new_block) != new_count:
            raise PatchError(
                "invalid_diff", "hunk line counts do not match its header"
            )
        hunks.append(
            {
                "old_start": old_start,
                "old_count": old_count,
                "old_block": old_block,
                "new_block": new_block,
                "old_marker": old_marker,
                "new_marker": new_marker,
            }
        )
        total_added += hunk_added
        total_removed += hunk_removed

    # --- Apply hunks sequentially against the evolving line list. ---
    delta = 0
    result_ends_with_newline = ends_with_newline
    for h_idx, hunk in enumerate(hunks):
        old_block = hunk["old_block"]
        new_block = hunk["new_block"]
        if hunk["old_count"] > 0:
            pos = hunk["old_start"] - 1 + delta
        else:
            pos = hunk["old_start"] + delta
        if pos < 0 or pos + len(old_block) > len(lines):
            raise PatchError(
                "patch_conflict", f"hunk {h_idx + 1} is out of range"
            )
        if lines[pos : pos + len(old_block)] != old_block:
            raise PatchError(
                "patch_conflict",
                f"hunk {h_idx + 1} context does not match at line {pos + 1}",
            )
        touches_eof = pos + len(old_block) == len(lines)
        is_last_hunk = h_idx == len(hunks) - 1
        if (hunk["old_marker"] or hunk["new_marker"]) and not (
            is_last_hunk and touches_eof
        ):
            raise PatchError(
                "invalid_diff",
                "'\\ No newline' marker is only allowed at end of file",
            )
        if is_last_hunk and touches_eof:
            if old_block:
                if hunk["old_marker"] != (not ends_with_newline):
                    raise PatchError(
                        "patch_conflict",
                        "trailing-newline state does not match the diff",
                    )
                result_ends_with_newline = not hunk["new_marker"]
            else:
                if hunk["old_marker"]:
                    raise PatchError(
                        "invalid_diff",
                        "'\\ No newline' marker on an insertion-only hunk",
                    )
                if not ends_with_newline:
                    raise PatchError(
                        "patch_conflict",
                        "cannot append after a line without a trailing newline",
                    )
                result_ends_with_newline = not hunk["new_marker"]
        lines[pos : pos + len(old_block)] = new_block
        delta += len(new_block) - len(old_block)

    return _join_text_lines(lines, result_ends_with_newline), {
        "hunks": len(hunks),
        "lines_added": total_added,
        "lines_removed": total_removed,
    }
