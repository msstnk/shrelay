"""Command execution sessions (thread based, transport independent)."""
from __future__ import annotations

import codecs
import re
import select
import signal
import os
import subprocess
import threading
import time
import secrets
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Optional

from .util import (
    CLEANUP_INTERVAL_SEC,
    DEFAULT_TAIL_LINES,
    FLOOD_THROTTLE_SEC,
    READ_CHUNK_SIZE,
    log_line,
    truncate_line_tail_utf8,
)


# After the main process exits, reader threads get this long to drain
# the pipes before EOF is forced on them (see _wait_for_exit).
_READER_DRAIN_GRACE_SEC = 1.0
# Poll interval for the reader threads' poll loop.
_READ_POLL_SEC = 0.1

# find_match / wait_for_match search at most this many leading
# characters of each buffered line. A buffered line can be as large
# as the per-session output cap, and an unbounded search lets a
# pathological pattern run for an unbounded time on such a line; a
# pattern whose only match lies beyond this prefix does not match.
_MATCH_SEARCH_CHARS = 64 * 1024


class Session:
    """Represents a single command execution and its output buffer."""

    def __init__(
        self,
        session_id: str,
        command: str,
        proc: subprocess.Popen[bytes],
        started_at: str,
        started_mono: float,
        max_output_bytes: int,
        on_output_appended: Any,
        on_exited: Any,
        output_sink: Optional[BinaryIO] = None,
        output_sink_name: Optional[str] = None,
    ) -> None:
        self.session_id = session_id
        self.command = command
        self.proc = proc
        self.pid = proc.pid
        self.started_at = started_at
        self.started_mono = started_mono
        self.max_output_bytes = max_output_bytes
        self._on_output_appended = on_output_appended
        self._on_exited = on_exited
        self.output_sink = output_sink
        self.output_sink_name = output_sink_name
        self._sink_failed = False

        self.lock = threading.Lock()
        self.stdin_lock = threading.Lock()
        self.stdin_closed = False
        self.done_event = threading.Event()
        self.activity_event = threading.Event()
        self._force_eof = threading.Event()

        self.status = "running"
        self.exit_code: Optional[int] = None
        self.term_signal: Optional[int] = None
        self.ended_mono: Optional[float] = None

        # Each entry: (abs_line_no, text, byte_len)
        self.lines: deque[tuple[int, str, int]] = deque()
        self.buffered_bytes = 0
        self.total_lines = 0
        self.dropped_lines = 0
        self.dropped_bytes = 0

        self._stdout_thread = threading.Thread(
            target=self._read_stream,
            args=(proc.stdout,),
            name=f"shrelay-out-{session_id[:8]}",
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stream,
            args=(proc.stderr,),
            name=f"shrelay-err-{session_id[:8]}",
            daemon=True,
        )
        self._waiter_thread = threading.Thread(
            target=self._wait_for_exit,
            name=f"shrelay-wait-{session_id[:8]}",
            daemon=True,
        )

    def start_io(self) -> None:
        self._stdout_thread.start()
        self._stderr_thread.start()
        self._waiter_thread.start()

    def _append_line(self, line: str) -> None:
        kept_str, kept_bytes, cut_bytes = truncate_line_tail_utf8(
            line, self.max_output_bytes
        )
        delta = kept_bytes
        with self.lock:
            self.total_lines += 1
            seq = self.total_lines
            if cut_bytes > 0:
                self.dropped_bytes += cut_bytes
            self.lines.append((seq, kept_str, kept_bytes))
            self.buffered_bytes += kept_bytes
            if self.output_sink is not None and not self._sink_failed:
                try:
                    self.output_sink.write(line.encode("utf-8") + b"\n")
                    self.output_sink.flush()
                except OSError:
                    self._sink_failed = True
            while self.buffered_bytes > self.max_output_bytes and self.lines:
                _, _, old_bytes = self.lines.popleft()
                self.buffered_bytes -= old_bytes
                self.dropped_lines += 1
                self.dropped_bytes += old_bytes
                delta -= old_bytes

        self.activity_event.set()
        self._on_output_appended(delta)

    def _read_stream(self, stream: Any) -> None:
        if stream is None:
            return
        fd = stream.fileno()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""
        # Byte length of pending, maintained incrementally: encoding
        # the whole pending string after every chunk would make a
        # long newline-free stream cost quadratic time. The counter
        # is recomputed from scratch only when a truncation happens.
        pending_bytes = 0
        # select.poll has no per-descriptor count limit, unlike
        # select.select, which raises for fd >= FD_SETSIZE.
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        try:
            while not self._force_eof.is_set():
                try:
                    events = poller.poll(int(_READ_POLL_SEC * 1000))
                except (OSError, ValueError):
                    break
                if not events:
                    continue
                try:
                    chunk = os.read(fd, READ_CHUNK_SIZE)
                except OSError:
                    break
                if not chunk:
                    break
                text = decoder.decode(chunk, final=False)
                if not text:
                    continue
                combined = pending + text
                combined_bytes = pending_bytes + len(text.encode("utf-8"))
                parts = combined.split("\n")
                pending = parts.pop()
                # Each completed line was followed by its "\n" in
                # combined, so what remains is exactly pending.
                pending_bytes = combined_bytes - sum(
                    len(line.encode("utf-8")) + 1 for line in parts
                )
                for line in parts:
                    self._append_line(line)

                # Guard against unbounded memory if a stream emits huge data without newlines.
                if pending_bytes > self.max_output_bytes * 2:
                    kept, _, cut = truncate_line_tail_utf8(
                        pending, self.max_output_bytes
                    )
                    if cut > 0:
                        with self.lock:
                            self.dropped_bytes += cut
                    pending = kept
                    pending_bytes = len(pending.encode("utf-8"))

                # Throttle flooding producers: while the buffer is full,
                # pause reading so the pipe fills and the child blocks on
                # write instead of spinning this thread on decode/split.
                with self.lock:
                    buffer_full = (
                        self.buffered_bytes
                        >= self.max_output_bytes - READ_CHUNK_SIZE
                    )
                if buffer_full:
                    time.sleep(FLOOD_THROTTLE_SEC)

            tail_text = decoder.decode(b"", final=True)
            if tail_text:
                combined = pending + tail_text
                parts = combined.split("\n")
                pending = parts.pop()
                for line in parts:
                    self._append_line(line)

            if pending:
                self._append_line(pending)
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def _wait_for_exit(self) -> None:
        returncode = self.proc.wait()
        ended_mono = time.monotonic()

        # The main process has exited, so the session is over. The
        # reader threads normally finish at pipe EOF right away; give
        # them a short grace to drain what is left. A descendant that
        # inherited the pipes can hold them open indefinitely, so
        # after the grace EOF is forced on the readers and anything
        # the descendant writes after that is dropped, rather than
        # keeping the session "running" until the descendant exits.
        for thread in (self._stdout_thread, self._stderr_thread):
            thread.join(timeout=_READER_DRAIN_GRACE_SEC)
        if self._stdout_thread.is_alive() or self._stderr_thread.is_alive():
            self._force_eof.set()
            for thread in (self._stdout_thread, self._stderr_thread):
                thread.join(timeout=_READER_DRAIN_GRACE_SEC)

        if self.output_sink is not None:
            try:
                self.output_sink.close()
            except OSError:
                pass
            self.output_sink = None

        with self.stdin_lock:
            if not self.stdin_closed and self.proc.stdin is not None:
                try:
                    self.proc.stdin.close()
                except OSError:
                    pass
                self.stdin_closed = True

        with self.lock:
            self.status = "exited"
            self.ended_mono = ended_mono
            if returncode < 0:
                self.exit_code = None
                self.term_signal = -returncode
            else:
                self.exit_code = returncode
                self.term_signal = None
            elapsed = ended_mono - self.started_mono
            exit_code = self.exit_code
            term_signal = self.term_signal

        self.done_event.set()
        self.activity_event.set()
        log_line(
            f"session_end exit_code={exit_code} "
            f"term_signal={term_signal} elapsed={elapsed:.3f}s "
            f"id={self.session_id} pid={self.pid}"
        )
        self._on_exited()

    def to_dict(self) -> dict[str, Any]:
        with self.lock:
            if self.ended_mono is not None:
                elapsed = self.ended_mono - self.started_mono
            else:
                elapsed = time.monotonic() - self.started_mono
            return {
                "session_id": self.session_id,
                "command": self.command,
                "pid": self.pid,
                "started_at": self.started_at,
                "elapsed_sec": round(elapsed, 6),
                "status": self.status,
                "exit_code": self.exit_code,
                "term_signal": self.term_signal,
                "output_to": self.output_sink_name,
            }

    def get_output_payload(
        self,
        tail: Optional[int] = None,
        from_line: Optional[int] = None,
        lines_count: Optional[int] = None,
    ) -> dict[str, Any]:
        with self.lock:
            if self.ended_mono is not None:
                elapsed = self.ended_mono - self.started_mono
            else:
                elapsed = time.monotonic() - self.started_mono

            base = {
                "session_id": self.session_id,
                "command": self.command,
                "pid": self.pid,
                "started_at": self.started_at,
                "elapsed_sec": round(elapsed, 6),
                "status": self.status,
                "exit_code": self.exit_code,
                "term_signal": self.term_signal,
                "output_to": self.output_sink_name,
            }

            total_lines = self.total_lines
            dropped_lines = self.dropped_lines
            dropped_bytes = self.dropped_bytes

            selected: list[tuple[int, str, int]]
            if from_line is not None:
                count = lines_count if lines_count is not None else DEFAULT_TAIL_LINES
                if count <= 0 or from_line > total_lines or not self.lines:
                    selected = []
                else:
                    end_line = from_line + count - 1
                    first_kept = self.lines[0][0]
                    # Compute slice indices in self.lines (1-based contiguous sequences)
                    start_idx = max(0, from_line - first_kept)
                    end_idx = min(len(self.lines), end_line - first_kept + 1)
                    if start_idx >= end_idx:
                        selected = []
                    else:
                        buf_list = list(self.lines)
                        selected = buf_list[start_idx:end_idx]
            else:
                n = tail if tail is not None else DEFAULT_TAIL_LINES
                if n <= 0 or not self.lines:
                    selected = []
                elif n >= len(self.lines):
                    selected = list(self.lines)
                else:
                    buf_list = list(self.lines)
                    selected = buf_list[-n:]

            if selected:
                output_str = "\n".join(item[1] for item in selected) + "\n"
                first_line = selected[0][0]
                last_line = selected[-1][0]
            else:
                output_str = ""
                first_line = 0
                last_line = total_lines

            base.update(
                {
                    "output": output_str,
                    "total_lines": total_lines,
                    "first_line": first_line,
                    "last_line": last_line,
                    "dropped_lines": dropped_lines,
                    "dropped_bytes": dropped_bytes,
                }
            )
            return base

    def wait_for_output(self, from_line: int, timeout: float) -> None:
        """Block until a line numbered >= from_line exists, the session
        exits, or timeout seconds elapse, whichever comes first.

        Safe to call from any thread (the HTTP handler calls it via
        asyncio.to_thread). activity_event is set on every appended
        line and on exit; the clear-then-recheck order below prevents
        lost wakeups.
        """
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            with self.lock:
                if self.total_lines >= from_line or self.status != "running":
                    return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self.activity_event.clear()
            with self.lock:
                if self.total_lines >= from_line or self.status != "running":
                    return
            self.activity_event.wait(remaining)


    def find_match(
        self, pattern: re.Pattern[str], from_line: int
    ) -> Optional[int]:
        """Return the seq of the first retained line >= from_line that
        matches pattern, or None. Only lines still in the buffer are
        searched; dropped lines are gone. Only the first
        _MATCH_SEARCH_CHARS characters of each line are searched."""
        with self.lock:
            for seq, text, _nbytes in self.lines:
                if seq >= from_line and pattern.search(
                    text[:_MATCH_SEARCH_CHARS]
                ):
                    return seq
            return None

    def wait_for_match(
        self,
        pattern: re.Pattern[str],
        from_line: int,
        timeout: float,
    ) -> Optional[int]:
        """Block until a retained line >= from_line matches pattern,
        the session exits, or timeout seconds elapse, whichever
        comes first. Returns the matching line's seq, or None.

        The scan cursor only moves forward, so each line is tested
        at most once per call, and the regex runs outside the lock
        on a snapshot. Safe to call from any thread.
        """
        deadline = time.monotonic() + max(0.0, timeout)
        cursor = from_line
        while True:
            with self.lock:
                snapshot = [
                    (seq, text)
                    for seq, text, _n in self.lines
                    if seq >= cursor
                ]
                running = self.status == "running"
            for seq, text in snapshot:
                if pattern.search(text[:_MATCH_SEARCH_CHARS]):
                    return seq
                cursor = seq + 1
            if not running:
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self.activity_event.clear()
            with self.lock:
                if self.total_lines >= cursor or self.status != "running":
                    continue
            self.activity_event.wait(remaining)

    def write_stdin(self, data: str, eof: bool) -> None:
        """Write data to child stdin and optionally close it.

        Raises:
            RuntimeError("session_exited") if already exited.
            BrokenPipeError / OSError if pipe is broken or already closed.
        """
        with self.lock:
            if self.status != "running":
                raise RuntimeError("session_exited")

        with self.stdin_lock:
            if self.stdin_closed or self.proc.stdin is None:
                raise BrokenPipeError("stdin is closed")
            if data:
                # proc.stdin is an unbuffered FileIO (bufsize=0), so
                # one write() may accept only part of the data; loop
                # until all of it has been written.
                view = memoryview(data.encode("utf-8"))
                while view:
                    written = self.proc.stdin.write(view)
                    if not written:
                        raise BrokenPipeError(
                            "stdin write made no progress"
                        )
                    view = view[written:]
                self.proc.stdin.flush()
            if eof:
                self.proc.stdin.close()
                self.stdin_closed = True

    def send_signal(self, sig: int) -> None:
        """Send signal to the child's process group."""
        with self.lock:
            if self.status != "running":
                raise RuntimeError("session_exited")
        try:
            os.killpg(self.pid, sig)
        except ProcessLookupError as exc:
            raise RuntimeError("session_exited") from exc


class SessionManager:
    """Manages active and exited sessions, limits, and background cleanup."""

    def __init__(
        self,
        shell_argv: list[str],
        max_sessions: int,
        max_output_bytes: int,
        max_total_bytes: int,
        session_ttl: float,
        term_grace: float,
        path_prepend: Optional[list[Path]] = None,
    ) -> None:
        self.shell_argv = shell_argv
        self.max_sessions = max_sessions
        self.max_output_bytes = max_output_bytes
        self.max_total_bytes = max_total_bytes
        self.session_ttl = session_ttl
        self.term_grace = term_grace
        self.path_prepend: list[Path] = (
            list(path_prepend) if path_prepend else []
        )

        self._lock = threading.Lock()
        self._sessions: dict[str, Session] = {}
        # Running estimate of the total buffered bytes across all
        # sessions, kept so the full enforcement scan does not have
        # to run on every appended line (see _note_output_appended).
        self._estimate_lock = threading.Lock()
        self._total_bytes_estimate = 0
        self._stop_event = threading.Event()
        self._cleanup_thread = threading.Thread(
            target=self._cleanup_loop,
            name="shrelay-cleanup",
            daemon=True,
        )

    def start_cleanup(self) -> None:
        self._cleanup_thread.start()

    def stop_cleanup(self) -> None:
        self._stop_event.set()

    def create_session(
        self,
        command: str,
        cwd: Optional[str],
        env: Optional[dict[str, str]],
        output_sink: Optional[BinaryIO] = None,
        output_sink_name: Optional[str] = None,
    ) -> Session:
        with self._lock:
            running_count = 0
            for sess in self._sessions.values():
                with sess.lock:
                    if sess.status == "running":
                        running_count += 1
            if running_count >= self.max_sessions:
                raise OverflowError("max_sessions limit reached")

            full_env = os.environ.copy()
            if self.path_prepend:
                existing_path = full_env.get("PATH", "")
                components = (
                    existing_path.split(os.pathsep) if existing_path else []
                )
                prepend: list[str] = []
                for prepend_path in self.path_prepend:
                    prepend_str = str(prepend_path)
                    if prepend_str not in prepend:
                        prepend.append(prepend_str)
                remaining = [c for c in components if c not in prepend]
                full_env["PATH"] = os.pathsep.join(prepend + remaining)
            if env:
                full_env.update(env)

            argv = self.shell_argv + [command]
            started_at = datetime.now().astimezone().isoformat()
            started_mono = time.monotonic()
            session_id = secrets.token_hex(4)
            while session_id in self._sessions:
                session_id = secrets.token_hex(4)

            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                cwd=cwd,
                env=full_env,
                bufsize=0,
            )

            session = Session(
                session_id=session_id,
                command=command,
                proc=proc,
                started_at=started_at,
                started_mono=started_mono,
                max_output_bytes=self.max_output_bytes,
                on_output_appended=self._note_output_appended,
                on_exited=self._on_session_exited,
                output_sink=output_sink,
                output_sink_name=output_sink_name,
            )
            self._sessions[session_id] = session

        cmd_preview = command[:120]
        log_line(
            f"session_start command={cmd_preview!r} "
            f"id={session.session_id} pid={session.pid}"
        )
        session.start_io()
        return session

    def get_session(self, session_id: str) -> Optional[Session]:
        with self._lock:
            return self._sessions.get(session_id)

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            sessions = sorted(
                self._sessions.values(), key=lambda s: s.started_mono
            )
        return [s.to_dict() for s in sessions]

    def delete_session(self, session_id: str) -> str:
        """Delete an exited session.

        Returns "deleted", "not_found", or "running".
        """
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return "not_found"
            with session.lock:
                if session.status != "exited":
                    return "running"
                buffered = session.buffered_bytes
            del self._sessions[session_id]
            self._note_session_removed(buffered)
            return "deleted"

    def kill_session(self, session: Session) -> dict[str, Any]:
        """Send SIGTERM and schedule SIGKILL after term_grace in background."""
        session.send_signal(signal.SIGTERM)

        def _escalate() -> None:
            if not session.done_event.wait(timeout=self.term_grace):
                try:
                    os.killpg(session.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        threading.Thread(
            target=_escalate,
            name=f"shrelay-kill-{session.session_id[:8]}",
            daemon=True,
        ).start()
        return session.to_dict()

    def _note_output_appended(self, delta: int) -> None:
        """Update the buffered-bytes estimate after an appended line.

        The full enforcement scan takes the manager lock and every
        session lock, so it runs only when this lightweight estimate
        says the total cap may be exceeded; the scan resyncs the
        estimate to the measured total.
        """
        with self._estimate_lock:
            self._total_bytes_estimate += delta
            over_cap = self._total_bytes_estimate > self.max_total_bytes
        if over_cap:
            self.enforce_total_bytes_limit()

    def _on_session_exited(self) -> None:
        """Enforce the total cap when a session exit may have made
        eviction possible and the estimate says the cap is exceeded."""
        with self._estimate_lock:
            over_cap = self._total_bytes_estimate > self.max_total_bytes
        if over_cap:
            self.enforce_total_bytes_limit()

    def _note_session_removed(self, buffered_bytes: int) -> None:
        with self._estimate_lock:
            self._total_bytes_estimate -= buffered_bytes

    def enforce_total_bytes_limit(self) -> None:
        """Evict oldest exited sessions if total buffered bytes exceed limit."""
        with self._lock:
            total_bytes = 0
            exited: list[tuple[float, str, int]] = []
            for sid, sess in self._sessions.items():
                with sess.lock:
                    b = sess.buffered_bytes
                    total_bytes += b
                    if sess.status == "exited" and sess.ended_mono is not None:
                        exited.append((sess.ended_mono, sid, b))

            with self._estimate_lock:
                self._total_bytes_estimate = total_bytes

            if total_bytes <= self.max_total_bytes or not exited:
                return

            exited.sort(key=lambda item: item[0])
            for _, sid, b in exited:
                if total_bytes <= self.max_total_bytes:
                    break
                if sid in self._sessions:
                    del self._sessions[sid]
                    total_bytes -= b

            with self._estimate_lock:
                self._total_bytes_estimate = total_bytes

    def cleanup_expired(self) -> None:
        now = time.monotonic()
        with self._lock:
            to_delete: list[tuple[str, int]] = []
            for sid, sess in self._sessions.items():
                with sess.lock:
                    if (
                        sess.status == "exited"
                        and sess.ended_mono is not None
                        and (now - sess.ended_mono) >= self.session_ttl
                    ):
                        to_delete.append((sid, sess.buffered_bytes))
            for sid, buffered in to_delete:
                del self._sessions[sid]
                self._note_session_removed(buffered)
        self.enforce_total_bytes_limit()

    def _cleanup_loop(self) -> None:
        while not self._stop_event.wait(CLEANUP_INTERVAL_SEC):
            try:
                self.cleanup_expired()
            except Exception as exc:
                log_line(f"cleanup_error: {exc}")

    def shutdown_all(self) -> None:
        """Terminate all running sessions on daemon shutdown."""
        self.stop_cleanup()
        with self._lock:
            running = [
                s for s in self._sessions.values() if s.status == "running"
            ]
        if not running:
            return

        for sess in running:
            try:
                os.killpg(sess.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

        deadline = time.monotonic() + self.term_grace
        for sess in running:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                sess.done_event.wait(timeout=remaining)

        for sess in running:
            if not sess.done_event.is_set():
                try:
                    os.killpg(sess.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        for sess in running:
            sess.done_event.wait(timeout=2.0)
