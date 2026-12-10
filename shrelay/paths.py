"""Path confinement for file transfer and exec cwd.

File opens go through openat2(RESOLVE_BENEATH) where available, so
path resolution and the open are a single kernel operation: a path
component swapped for an escaping symlink between a userspace check
and the open cannot redirect the operation outside the root. When
openat2 is unavailable the helpers fall back to resolving the path
in userspace first (the previous behavior).
"""
from __future__ import annotations

import ctypes
import errno
import os
import platform
from collections.abc import Sequence
from pathlib import Path
from typing import Optional


def anchor_base(
    root: Path, extra_dirs: Sequence[Path], resolved: Path
) -> Optional[Path]:
    """Return the allowed directory containing resolved, or None."""
    for base in (root, *extra_dirs):
        if resolved == base or resolved.is_relative_to(base):
            return base
    return None


def resolve_transfer_path(
    root: Path,
    raw_path: Optional[str],
    allow_empty: bool = False,
    check_parent: bool = False,
    extra_dirs: Sequence[Path] = (),
) -> Path:
    """Resolve and validate a path under root or an extra directory.

    Relative paths resolve against root and are accepted when the
    resolved path lies under root or one of the extra directories
    (the same rule resolve_exec_cwd applies). Absolute paths are
    accepted only when extra_dirs is non-empty and the resolved
    path lies under root or one of the extra directories.

    Raises ValueError if the path is invalid or escapes every
    allowed directory.
    """
    if raw_path is None:
        if allow_empty:
            return root
        raise ValueError("path parameter is required")

    if "\x00" in raw_path:
        raise ValueError("path must not contain NUL bytes")

    if raw_path == "":
        if allow_empty:
            return root
        raise ValueError("path must not be empty")

    if raw_path.startswith("/") or Path(raw_path).is_absolute():
        if not extra_dirs:
            raise ValueError("path must be relative")
        try:
            resolved = Path(raw_path).resolve()
        except OSError as exc:
            raise ValueError(f"failed to resolve path: {exc}") from exc
        base = anchor_base(root, extra_dirs, resolved)
        if base is None:
            raise ValueError("path escapes root directory")
        if check_parent:
            try:
                resolved_parent = resolved.parent.resolve()
            except OSError as exc:
                raise ValueError(
                    f"failed to resolve parent path: {exc}"
                ) from exc
            if not resolved_parent.is_relative_to(base):
                raise ValueError("parent path escapes root directory")
        return resolved

    candidate = Path(root, raw_path)
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise ValueError(f"failed to resolve path: {exc}") from exc

    base = anchor_base(root, extra_dirs, resolved)
    if base is None:
        raise ValueError("path escapes root directory")

    if check_parent:
        try:
            resolved_parent = resolved.parent.resolve()
        except OSError as exc:
            raise ValueError(f"failed to resolve parent path: {exc}") from exc
        if not resolved_parent.is_relative_to(base):
            raise ValueError("parent path escapes root directory")

    return resolved


def resolve_exec_cwd(
    root_dir: Path, extra_dirs: list[Path], raw: str
) -> Optional[Path]:
    """Resolve an /exec cwd value against the allowed roots.

    An empty string means the root directory. Relative paths are resolved
    against the root directory. Returns None when the resolved path is not
    an existing directory under the root directory or an extra allowed
    directory.
    """
    if raw == "":
        return root_dir
    try:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = root_dir / candidate
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return None
    if not resolved.is_dir():
        return None
    for base in (root_dir, *extra_dirs):
        if resolved == base or resolved.is_relative_to(base):
            return resolved
    return None


# --- openat2 support ---------------------------------------------------

_SYS_OPENAT2 = 437  # x86_64 and aarch64
_RESOLVE_BENEATH = 0x00000008
_RESOLVE_NO_MAGICLINKS = 0x00000002

_libc = ctypes.CDLL(None, use_errno=True)
_libc.syscall.restype = ctypes.c_long


class _OpenHow(ctypes.Structure):
    _fields_ = [
        ("flags", ctypes.c_uint64),
        ("mode", ctypes.c_uint64),
        ("resolve", ctypes.c_uint64),
    ]


def _openat2(dirfd: int, path: str, flags: int, mode: int) -> int:
    if not flags & os.O_CREAT:
        # The kernel requires mode to be 0 unless O_CREAT is set.
        mode = 0
    how = _OpenHow(
        flags, mode, _RESOLVE_BENEATH | _RESOLVE_NO_MAGICLINKS
    )
    fd = _libc.syscall(
        _SYS_OPENAT2,
        ctypes.c_int(dirfd),
        path.encode("utf-8"),
        ctypes.byref(how),
        ctypes.c_size_t(ctypes.sizeof(how)),
    )
    if fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return int(fd)


_openat2_available_cache: Optional[bool] = None


def openat2_available() -> bool:
    """Probe once whether the openat2 syscall works on this host."""
    global _openat2_available_cache
    if _openat2_available_cache is not None:
        return _openat2_available_cache
    ok = False
    if platform.machine() in ("x86_64", "AMD64", "aarch64", "arm64"):
        try:
            root_fd = os.open(
                "/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
            )
            try:
                fd = _openat2(
                    root_fd,
                    ".",
                    os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC,
                    0,
                )
                os.close(fd)
                ok = True
            finally:
                os.close(root_fd)
        except OSError:
            ok = False
    _openat2_available_cache = ok
    return ok


def _open_root_fd(root: Path) -> int:
    return os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)


def open_beneath(
    root: Path,
    raw_path: Optional[str],
    flags: int,
    mode: int = 0o666,
    allow_empty: bool = False,
    extra_dirs: Sequence[Path] = (),
) -> int:
    """Open raw_path confined to root or an extra directory; return an fd.

    With openat2 available the kernel resolves the path beneath root
    atomically with the open; an escaping component raises ValueError
    (EXDEV). Without openat2 this opens the userspace-resolved path.
    Other OSError subclasses (FileNotFoundError and so on) propagate
    unchanged.
    """
    resolved = resolve_transfer_path(
        root,
        raw_path,
        allow_empty=allow_empty,
        check_parent=False,
        extra_dirs=extra_dirs,
    )
    if not openat2_available():
        return os.open(resolved, flags, mode)
    base = anchor_base(root, extra_dirs, resolved)
    assert base is not None  # resolve_transfer_path already checked
    rel = resolved.relative_to(base).as_posix()
    root_fd = _open_root_fd(base)
    try:
        if rel == ".":
            return os.dup(root_fd)
        return _openat2(root_fd, rel, flags, mode)
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            raise ValueError("path escapes root directory") from exc
        raise
    finally:
        os.close(root_fd)


def open_parent_beneath(
    root: Path,
    raw_path: Optional[str],
    extra_dirs: Sequence[Path] = (),
) -> tuple[int, str]:
    """Open the parent directory of raw_path beneath its anchor.

    Returns (parent_fd, basename). parent_fd is -1 when openat2 is
    unavailable; callers then fall back to path-based operations on
    the resolved target path.
    """
    resolved = resolve_transfer_path(
        root,
        raw_path,
        allow_empty=False,
        check_parent=True,
        extra_dirs=extra_dirs,
    )
    if not openat2_available():
        return -1, resolved.name
    base = anchor_base(root, extra_dirs, resolved)
    assert base is not None  # resolve_transfer_path already checked
    parent_rel = resolved.parent.relative_to(base).as_posix()
    root_fd = _open_root_fd(base)
    try:
        if parent_rel == ".":
            return os.dup(root_fd), resolved.name
        fd = _openat2(
            root_fd,
            parent_rel,
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC,
            0,
        )
        return fd, resolved.name
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            raise ValueError(
                "parent path escapes root directory"
            ) from exc
        raise
    finally:
        os.close(root_fd)


def mkdirs_beneath(root: Path, raw_path: Optional[str]) -> None:
    """Create the directory raw_path (relative to root) and its parents.

    Each existing prefix is re-opened with openat2 against the root,
    so a component swapped for an escaping symlink fails with
    ValueError instead of creating directories outside root. Without
    openat2 this is Path.mkdir(parents=True, exist_ok=True) on the
    resolved path.
    """
    resolved = resolve_transfer_path(
        root, raw_path, allow_empty=True, check_parent=False
    )
    rel = resolved.relative_to(root).as_posix()
    if rel == ".":
        return
    if not openat2_available():
        resolved.mkdir(parents=True, exist_ok=True)
        return
    parts = rel.split("/")
    root_fd = _open_root_fd(root)
    try:
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            try:
                fd = _openat2(
                    root_fd,
                    prefix,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC,
                    0,
                )
                os.close(fd)
                continue
            except FileNotFoundError:
                pass
            except OSError as exc:
                if exc.errno == errno.EXDEV:
                    raise ValueError(
                        "path escapes root directory"
                    ) from exc
                raise
            if i == 1:
                parent_fd = root_fd
                close_parent = False
            else:
                parent_fd = _openat2(
                    root_fd,
                    "/".join(parts[: i - 1]),
                    os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC,
                    0,
                )
                close_parent = True
            try:
                os.mkdir(parts[i - 1], 0o777, dir_fd=parent_fd)
            except FileExistsError:
                pass
            finally:
                if close_parent:
                    os.close(parent_fd)
    finally:
        os.close(root_fd)
