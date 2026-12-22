"""Daemon startup: resolve config, chdir, drop privileges, serve."""
from __future__ import annotations

import errno
import os
import sys
from typing import Any, Optional

from aiohttp import web

from .config import parse_and_validate_args
from .paths import openat2_available
from .server import create_app
from .sessions import SessionManager
from .util import enable_no_new_privs, log_line


def main(argv: Optional[list[str]] = None) -> None:
    # 1. Parse and validate CLI arguments (including --cwd).
    args, allow_networks, shell_argv, root_dir = parse_and_validate_args(argv)

    # 2. Change working directory to root_dir before setting PR_SET_NO_NEW_PRIVS.
    try:
        os.chdir(root_dir)
    except OSError as exc:
        sys.stderr.write(f"error: failed to chdir to '{root_dir}': {exc}\n")
        sys.exit(2)
    os.environ["PWD"] = str(root_dir)

    # 3. Enforce PR_SET_NO_NEW_PRIVS before spawning any child process.
    enable_no_new_privs()

    # 4. Create the session manager and the HTTP application.
    manager = SessionManager(
        shell_argv=shell_argv,
        max_sessions=args.max_sessions,
        max_output_bytes=args.max_output_bytes,
        max_total_bytes=args.max_total_bytes,
        session_ttl=args.session_ttl,
        term_grace=args.term_grace,
        path_prepend=args.path_prepend,
    )
    app = create_app(
        manager=manager,
        allow_networks=allow_networks,
        default_wait=args.default_wait,
        max_wait=args.max_wait,
        root_dir=root_dir,
        max_file_bytes=args.max_file_bytes,
        auth_token=args.auth_token,
        extra_cwd_dirs=args.extra_cwd_dirs,
        access_common_name=args.access_common_name,
        access_team_domain=args.access_team_domain,
        access_aud=args.access_aud,
        max_concurrent_waits=args.max_concurrent_waits,
    )

    if not openat2_available():
        log_line(
            "warning: openat2 unavailable; file API falls back to "
            "userspace path resolution"
        )

    manager.start_cleanup()

    log_line(
        f"started bind={args.host}:{args.port} cwd={str(root_dir)!r} "
        f"shell={args.shell!r} no_new_privs=1 allow_cidr={[str(n) for n in allow_networks]} "
        f"config={args.config_path!r} auth=bearer "
        f"extra_cwd_dirs={[str(p) for p in args.extra_cwd_dirs]} "
        f"jwt_verify={'on' if (args.access_team_domain and args.access_aud) else 'off'}"
    )

    async def _on_shutdown(_app: web.Application) -> None:
        log_line("shutting down")
        manager.shutdown_all()
        log_line("stopped")

    app.on_shutdown.append(_on_shutdown)

    try:
        web.run_app(
            app,
            host=args.host,
            port=args.port,
            access_log=None,
            handler_cancellation=True,
            print=None,
        )
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            sys.stderr.write(
                f"error: port {args.port} on {args.host} is already in use\n"
            )
        else:
            sys.stderr.write(
                f"error: failed to bind {args.host}:{args.port}: {exc}\n"
            )
        sys.exit(1)

    sys.exit(0)


if __name__ == "__main__":
    main()
