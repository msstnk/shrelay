"""Regression tests for the path_prepend config key.

Pins:

- config resolution of path_prepend entries (``~`` expansion against
  HOME, entries that are not existing directories skipped, a value
  that is not a list of strings rejected at startup, and the
  generated first-run config carrying an empty list)
- the PATH a SessionManager child process actually gets (prepend
  entries in config order ahead of the inherited PATH, an entry
  already present in the inherited PATH not duplicated, a request
  env PATH replacing the computed PATH outright, and an empty
  prepend leaving the inherited PATH untouched)
"""

import json
import os
from pathlib import Path

import pytest

from shrelay.config import parse_and_validate_args
from shrelay.sessions import SessionManager
from tests.test_config_values import write_config


def _parse(tmp_path, extra):
    cfg = write_config(str(tmp_path), extra)
    args, _networks, _shell_argv, _root_dir = parse_and_validate_args(
        ["--config", str(cfg)]
    )
    return args


def test_path_prepend_tilde_entry_resolves_against_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    bin_dir = home / "bin"
    bin_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    args = _parse(tmp_path, {"path_prepend": ["~/bin"]})
    assert args.path_prepend == [bin_dir.resolve()]


def test_path_prepend_skips_entries_that_are_not_directories(tmp_path):
    valid = tmp_path / "valid"
    valid.mkdir()
    a_file = tmp_path / "a-file"
    a_file.write_text("x")
    args = _parse(
        tmp_path,
        {
            "path_prepend": [
                str(valid),
                str(tmp_path / "missing"),
                str(a_file),
            ]
        },
    )
    assert args.path_prepend == [valid.resolve()]


@pytest.mark.parametrize(
    "bad_value",
    ["/usr/bin", ["/usr/bin", 123]],
    ids=["plain-string", "list-with-non-string"],
)
def test_path_prepend_rejects_non_list_of_strings(tmp_path, bad_value):
    cfg = write_config(str(tmp_path), {"path_prepend": bad_value})
    with pytest.raises(SystemExit) as excinfo:
        parse_and_validate_args(["--config", str(cfg)])
    assert excinfo.value.code == 1


def test_generated_config_contains_empty_path_prepend(tmp_path):
    cfg = tmp_path / "shrelay.json"
    with pytest.raises(SystemExit) as excinfo:
        parse_and_validate_args(["--config", str(cfg), "--cwd", str(tmp_path)])
    assert excinfo.value.code == 0
    data = json.loads(cfg.read_text())
    assert data["path_prepend"] == []


def _make_manager(path_prepend=None):
    return SessionManager(
        shell_argv=["bash", "-c"],
        max_sessions=8,
        max_output_bytes=1 << 20,
        max_total_bytes=8 << 20,
        session_ttl=300.0,
        term_grace=0.2,
        path_prepend=path_prepend,
    )


def _run(manager, command, env=None):
    session = manager.create_session(command=command, cwd=None, env=env)
    assert session.done_event.wait(10)
    return session.get_output_payload(tail=80)["output"].strip()


def _child_path(manager, env=None):
    return _run(manager, 'printf %s "$PATH"', env=env)


def test_child_path_prepends_entries_in_config_order(tmp_path, monkeypatch):
    dir_a = tmp_path / "dir-a"
    dir_a.mkdir()
    dir_b = tmp_path / "dir-b"
    dir_b.mkdir()
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    manager = _make_manager([dir_a, dir_b])
    assert _child_path(manager) == os.pathsep.join(
        [str(dir_a), str(dir_b), "/usr/bin", "/bin"]
    )


def test_child_path_finds_executable_in_prepended_dir(tmp_path, monkeypatch):
    dir_a = tmp_path / "dir-a"
    dir_a.mkdir()
    dummy = dir_a / "shrelay-dummy-tool"
    dummy.write_text("#!/bin/sh\nexit 0\n")
    dummy.chmod(0o755)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    manager = _make_manager([dir_a])
    assert _run(manager, "command -v shrelay-dummy-tool") == str(dummy)


def test_child_path_moves_prepended_entry_to_the_front(
    tmp_path, monkeypatch
):
    dir_a = tmp_path / "dir-a"
    dir_a.mkdir()
    dir_b = tmp_path / "dir-b"
    dir_b.mkdir()
    monkeypatch.setenv(
        "PATH", os.pathsep.join([str(dir_a), "/usr/bin", "/bin"])
    )
    manager = _make_manager([dir_a, dir_b])
    child_path = _child_path(manager)
    # dir_a is already a component of the inherited PATH, but a
    # prepend entry always comes first in config order: dir_a is
    # moved to the front with the rest of the prepend block, and
    # the inherited copy is dropped, so dir_a appears exactly once.
    assert child_path == os.pathsep.join(
        [str(dir_a), str(dir_b), "/usr/bin", "/bin"]
    )
    assert child_path.split(os.pathsep).count(str(dir_a)) == 1


def test_child_path_request_env_path_replaces_prepend(tmp_path):
    dir_a = tmp_path / "dir-a"
    dir_a.mkdir()
    manager = _make_manager([dir_a])
    assert _child_path(manager, env={"PATH": "/usr/bin:/bin"}) == "/usr/bin:/bin"


def test_child_path_empty_prepend_leaves_inherited_path(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert _child_path(_make_manager([])) == "/usr/bin:/bin"
    assert _child_path(_make_manager()) == "/usr/bin:/bin"
