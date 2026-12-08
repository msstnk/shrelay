import pytest

from shrelay.patching import PatchError, apply_unified_diff

ORIGINAL = "line one\nline two\nline three\n"
HUNK = "@@ -1,3 +1,3 @@\n line one\n-line two\n+line 2\n line three\n"
PATCHED = "line one\nline 2\nline three\n"


def test_hunks_only():
    new_text, stats = apply_unified_diff(ORIGINAL, HUNK, expected_path="a.txt")
    assert new_text == PATCHED
    assert stats["hunks"] == 1


def test_git_headers_matching_path():
    diff = "--- a/src/a.txt\n+++ b/src/a.txt\n" + HUNK
    new_text, _ = apply_unified_diff(ORIGINAL, diff, expected_path="src/a.txt")
    assert new_text == PATCHED


def test_plain_headers_matching_path():
    diff = "--- src/a.txt\n+++ src/a.txt\n" + HUNK
    new_text, _ = apply_unified_diff(ORIGINAL, diff, expected_path="src/a.txt")
    assert new_text == PATCHED


def test_header_path_mismatch_rejected():
    diff = "--- a/other.txt\n+++ b/other.txt\n" + HUNK
    with pytest.raises(PatchError) as excinfo:
        apply_unified_diff(ORIGINAL, diff, expected_path="src/a.txt")
    assert excinfo.value.code == "invalid_diff"


def test_header_paths_disagree_rejected():
    diff = "--- a/one.txt\n+++ b/two.txt\n" + HUNK
    with pytest.raises(PatchError) as excinfo:
        apply_unified_diff(ORIGINAL, diff)
    assert excinfo.value.code == "invalid_diff"


def test_no_expected_path_skips_path_assertion():
    diff = "--- a/any.txt\n+++ b/any.txt\n" + HUNK
    new_text, _ = apply_unified_diff(ORIGINAL, diff)
    assert new_text == PATCHED


def test_creation_header_rejected():
    diff = "--- /dev/null\n+++ b/new.txt\n" + HUNK
    with pytest.raises(PatchError) as excinfo:
        apply_unified_diff(ORIGINAL, diff, expected_path="new.txt")
    assert excinfo.value.code == "invalid_diff"


def test_deletion_header_rejected():
    diff = "--- a/a.txt\n+++ /dev/null\n" + HUNK
    with pytest.raises(PatchError) as excinfo:
        apply_unified_diff(ORIGINAL, diff, expected_path="a.txt")
    assert excinfo.value.code == "invalid_diff"
