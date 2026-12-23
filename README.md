# shrelay

shrelay is a personal backdoor for your own Linux machine: a small HTTP
JSON daemon that executes shell commands and transfers files on the host
it runs on. It exists so that its owner (and his AI assistant) can work
on the machine remotely.

The API is designed to be driven by an AI agent. Commands run as
sessions that accept input and can be polled, files are edited with
diffs instead of whole uploads, and output is read in slices, so
large content does not flood the agent's context. Point an
assistant at it (for example Meta's Muse, https://muse.ai) and
the assistant gains a working CLI on your machine: it can run
builds, read logs, and fix what it finds, instead of only telling
you what to type.

It is designed to serve only requests that arrive through
Cloudflare Access. See Security notes for the authentication
layers, what they do and do not guarantee, and why the daemon
must not be exposed in any other way.

## Contents

- [Usage examples](#usage-examples)
- [Diagram](#diagram)
- [Features](#features)
- [Setup and running](#setup-and-running)
- [Using it with Muse.ai](#using-it-with-museai)
- [Security notes](#security-notes)
- [Configuration](#configuration)
- [API](#api)
- [Authorship](#authorship)
- [License](#license)
- [Trademarks](#trademarks)

## Usage examples

![Muse tidying merged branches through shrelay](docs/branch_cleanup_exchange.png)

*An actual exchange: Muse inspects this repository through
shrelay, offers to delete the leftover merged branches, and
carries it out (cute mistakes and all).*

Three everyday jobs, in API terms:

- **Run a command and follow its log**: `POST /exec` starts the
  command as a session; poll it with
  `GET /sessions/{session_id}?from=<next line>&follow=1` to watch
  new output arrive until the command exits, instead of
  re-fetching the whole log.
- **Patch a file**: `POST /patch` sends a unified diff together
  with the file's current SHA-256 (`expected_sha256`). The daemon
  applies the diff only if the file still matches, and answers
  409 otherwise, so an edit never lands on a file that changed
  underneath it.
- **Run the test suite**: `POST /exec` with the test command,
  then read the finished session: the payload reports `status`
  and `exit_code`, and its output tail carries the test summary,
  without the full log passing through the caller.

## Diagram

![shrelay diagram](docs/shrelay.svg)

*Serving suggestion: one daemon, running on your own machine,
exposed only through Cloudflare Access, with your agent doing the
typing.*

## Features

- **Session-managed command execution**: execute shell commands
  remotely and read their output. A call waits five seconds by
  default, then returns while the command keeps running; a running
  command takes input, signals, and stop requests, and its output
  stays retrievable for five minutes after it finishes. A wait can
  also end on an `expect` regex: the call returns as soon as an
  output line matches, so an agent can wait for a ready line or a
  step marker without polling.
- **Confined file access**: the file API (upload, download, patch,
  listing) works only inside the directory trees you choose (the
  root directory plus any `extra_allowed_dirs`), which keeps an
  agent's file edits from landing in the wrong place.
  Commands are not confined this way: they run with your account's
  normal permissions.
- **Patch and line-limited reads**: edit a file by sending a
  unified diff instead of the whole file, and read command output
  by line range and file contents by byte range. The API is built
  for agents: large content does not have to pass through the
  caller's context window.
- **Directory listing and file metadata**: list directories and
  inspect file metadata (size, modification time, SHA-256).
- **Layered authentication**: two mandatory layers (Cloudflare
  Access service token and the daemon's own Bearer token) plus
  optional JWT signature verification and an optional
  `common_name` check that pins the caller to one specific
  service token.
- **No new privileges**: the daemon runs with no-new-privileges set,
  so commands it runs cannot gain root through sudo.

The warning at the top of this page has a long version: read
[Security notes](#security-notes) before going through Setup.
## Setup and running

Requires Linux, Python 3.12+, and uv, plus a Cloudflare Access
application (with `cloudflared`) in front of the daemon.

Expose the daemon on a hostname of your own domain, for example
`cli.example.com`, through a Cloudflare Tunnel, and protect that
hostname with a Cloudflare Access application so that every request
is authenticated before it reaches the Cloudflare Tunnel. Do not publish the
daemon's own port directly.

For the tunnel itself, follow Cloudflare's guide:
[Create a tunnel](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/get-started/create-remote-tunnel/).
The Cloudflare-side procedures, product names, and dashboard
layout change over time, so this README does not reproduce them;
it covers only what shrelay itself needs from them.

Get the code first:

```
git clone https://github.com/msstnk/shrelay.git
cd shrelay
```

The daemon is run through `uv run`, which creates the project
environment and installs the dependencies from `pyproject.toml`
on first use (Python >= 3.12); there is no separate install step.

1. Issue a dedicated service token for shrelay in Cloudflare Access.
   Do not share one service token between applications. In the
   Access application for the daemon's hostname, add a policy that
   specifies that service token with the action "Service Auth". The
   token's Client ID is shown on the Service Token page; that is the
   value for `access_common_name` in the daemon config. See
   Cloudflare's [Service tokens](https://developers.cloudflare.com/access/service-auth/service-token/)
   documentation for creating, rotating, and revoking tokens.
2. Start the daemon once:

   ```
   uv run -m shrelay --cwd ~/work
   ```

   The first start only creates `~/.config/shrelay.json`, with a
   generated `auth_token` and every other key written out at its
   effective value, and exits again.
3. Edit `~/.config/shrelay.json`. Three keys need a decision
   before the daemon can serve (see [Configuration](#configuration)
   for the rest):
   - **`auth_token`** is already filled in with a generated value.
     Every request must carry it, and your client needs it too.
   - Set **`access_common_name`** to the service token's Client ID
     from step 1 (or `""` to disable the check). The generated file
     carries a placeholder that matches nothing, so this edit is
     not optional: with the placeholder in place, every request is
     rejected.
   - Check **`cwd`**: it names the directory tree the file API is
     confined to, and the default working directory for commands.
     The first start recorded the `--cwd` value (or the directory
     it was started in).

   Recommended: also set **`access_team_domain`** and
   **`access_aud`** to enable JWT signature verification.

   Then start the daemon again; it now binds 127.0.0.1:8765 and
   serves.
4. Verify the tunnel and authentication layers by calling
   `GET /whoami` through your public hostname, with the Access
   service token headers and the daemon Bearer token:

   ```
   curl -H "CF-Access-Client-Id: <client_id>" \
        -H "CF-Access-Client-Secret: <client_secret>" \
        -H "Authorization: Bearer <auth_token>" \
        https://cli.example.com/whoami
   ```

Run the daemon only while you are supervising the machine. It is not
a system service and is not meant to run unattended.

## Using it with Muse.ai

To connect Muse (Muse.ai) as the client agent:

1. Tell Muse: "Set up a custom connector for my shrelay daemon
   (https://github.com/msstnk/shrelay)." Giving Muse the repository
   URL lets it read what shrelay is instead of having to ask.
   Muse starts the custom connector setup and shows a secure entry
   page; enter the `auth_token` from `shrelay.json` there. The token
   is stored as the connector credential and is not pasted into chat.
2. Once Muse can call the daemon, its access log in your terminal
   shows the Access service token's Client ID
   (`access_common_name=...`). If you left `access_common_name`
   unset earlier, write that value into `shrelay.json` now and
   restart the daemon. If the value in the config is wrong, requests
   are rejected and the daemon log's access-denied line shows the
   presented `common_name`.

Operating shrelay with Muse has two practical consequences:

- Muse can reach your machine only while the daemon is running,
  and the daemon is meant to run only while you supervise it. Stop
  the daemon and Muse has no access at all.
- A call to the daemon needs two secrets, the Access service token
  and the daemon's Bearer token, but Muse's connector vault can
  supply only one credential per request (a request carrying two
  vault credentials is rejected). One of the two secrets therefore
  has to reach the agent another way. In the setup above, the
  Bearer token is the vault-backed one and the Access Client
  Secret is kept in a mode-600 file on the Muse side (the Client
  ID is an identifier, not a secret). Expect to hand the second
  secret to the agent directly, for example in chat, during setup.

For what the daemon can do, see the API section below.

## Security notes

- This is a backdoor by design. Anyone who passes the authentication
  layers can execute arbitrary commands as your user. Treat the
  Bearer token and the Access service token secret as equivalent to
  your account password; the config file that holds the Bearer token
  must stay mode 600.
- Never expose the daemon directly to the internet. The Cloudflare
  Access layer is not an optional extra. To keep it that way, the
  daemon binds to loopback by default, which is all it needs when
  `cloudflared` runs on the same host. When `cloudflared` runs on a
  different host, bind the daemon to an address that host can reach
  and pass `--allow-cidr` to restrict the accepted source addresses
  to that host; a non-loopback `--host` without `--allow-cidr` is
  refused at startup.
- The daemon sets PR_SET_NO_NEW_PRIVS, so commands cannot gain
  privileges through sudo or setuid binaries. Everything else runs
  with your full user privileges.
- Please note that PR_SET_NO_NEW_PRIVS only prevents privilege
  gain inside the daemon's own process tree. It is not a complete
  removal of sudo. Commands run as your user, so they can reach
  anything your user can reach, including the IPC endpoints of
  processes started outside the daemon, such as a tmux or screen
  server socket. Input injected into such a session runs outside
  the daemon's tree, where sudo works normally, subject only to
  its password prompt. The flag also does not confine reads,
  writes, or signals within your own account. If that matters,
  run the daemon as a dedicated user instead of your login user,
  or wrap the shell in bubblewrap as described in the next note.
- If the daemon's write access concerns you, wrap the shell in
  bubblewrap: set `shell` to `bwrap --ro-bind / / --bind
  /path/to/work_dir /path/to/work_dir --dev /dev --proc /proc
  --tmpfs /tmp --unshare-pid --die-with-parent bash -c`. Commands
  can then write only to the work directory and /tmp. Trade-offs:
  /dev is minimal (no GPU devices), writes under your home
  directory (for example tool caches) fail, reads and the network
  are not confined, and stopping a command lands only via the
  SIGKILL escalation after the term grace period, because SIGTERM
  is not delivered to a PID-namespace init.
- File API paths are opened with openat2 (RESOLVE_BENEATH) where
  available, so resolving a path and opening it are one kernel
  operation and the root-directory confinement cannot be raced by
  swapping a path component for a symlink. On hosts without
  openat2 the daemon falls back to resolving paths in userspace
  first and logs a warning at startup.
- The `access_common_name` check pins the caller to one Access
  service token. With `access_team_domain` and `access_aud` also set,
  the JWT's signature and its `iss` / `aud` / `exp` claims are
  verified first, so a forged `Cf-Access-Jwt-Assertion` header is
  rejected even by a request that reaches the daemon without going
  through Access. Unless both values are set, the check reads the
  unverified payload and only catches a misconfigured Access
  application that lets unauthenticated requests through; it does
  not help if the service token secret itself has leaked.
- This software has not been audited. Use it at your own risk.

## Configuration

The daemon reads `~/.config/shrelay.json` (mode 600; the path can
be changed with `--config`). On the first start the file does not
exist yet: the daemon writes it with a randomly generated
`auth_token` and every other key set to its effective value, then
exits, so the file can be edited before the daemon serves anything.
Every later start finds the file in place and starts serving. If
the file's permissions later grant group or other access, startup
logs a warning (it still starts). An empty `auth_token` is
rejected at startup.

Almost every command line option can also be set in the config
file; the table below lists every field. Every request must carry
at least `Authorization: Bearer <auth_token>`; a Cloudflare Access
JWT check can apply on top, depending on the config (see the table,
the field details below, and Security notes).

The file the first start writes looks like this (placeholder
values):

```json
{
  "auth_token": "<GENERATED_RANDOM_TOKEN>",
  "cwd": "/home/user/your_project",
  "shell": "bash -c",
  "host": "127.0.0.1",
  "port": 8765,
  "allow_cidr": [],
  "default_wait": 5.0,
  "max_wait": 60.0,
  "session_ttl": 300.0,
  "term_grace": 5.0,
  "max_sessions": 32,
  "max_concurrent_waits": 16,
  "max_output_bytes": 10485760,
  "max_total_bytes": 209715200,
  "max_file_bytes": 104857600,
  "extra_allowed_dirs": ["/tmp"],
  "path_prepend": [],
  "access_common_name": "YOUR_ACCESS_TOKEN_ID",
  "access_team_domain": "",
  "access_aud": ""
}
```

| Field | Default | Description |
| ----- | ------- | ----------- |
| `auth_token` | generated randomly | The daemon's Bearer token; every request must carry it |
| `cwd` | the directory the daemon was started in | Root directory for the file API and the default command working directory |
| `shell` | `bash -c` | Command shell prefix used to run commands |
| `host` | `127.0.0.1` | Bind address |
| `port` | `8765` | Bind port |
| `allow_cidr` | `[]` | Client CIDRs allowed to connect; required when `host` is not loopback |
| `default_wait` | `5` | Default synchronous wait (seconds) for `POST /exec` |
| `max_wait` | `60` | Maximum `wait_sec` (seconds) for `POST /exec` |
| `session_ttl` | `300` | Seconds a finished session is retained |
| `term_grace` | `5` | Grace seconds between SIGTERM and SIGKILL when a session is killed |
| `max_sessions` | `32` | Maximum concurrent running sessions |
| `max_concurrent_waits` | `16` | Maximum concurrent session waits; further waits are rejected with 429 |
| `max_output_bytes` | `10485760` | Output buffer cap per session (bytes) |
| `max_total_bytes` | `209715200` | Output buffer cap across all sessions (bytes) |
| `max_file_bytes` | `104857600` | File size limit for `GET /file`, `GET /file/meta`, `PUT /file` and `POST /patch` (bytes) |
| `extra_allowed_dirs` | `["/tmp"]` | Extra directories besides the root: allowed as an exec `cwd`, and file and git paths may address them by absolute path or by a relative path that resolves into them |
| `path_prepend` | `[]` | Directories prepended to the `PATH` of exec child processes; entries may use `~`, entries that are not existing directories are ignored with a warning, and a `PATH` set in a request's `env` replaces the result |
| `access_common_name` | `YOUR_ACCESS_TOKEN_ID` in the generated file | Access service token Client ID matched against the JWT `common_name` claim; empty disables the check |
| `access_team_domain` | `""` | Cloudflare One team domain; together with `access_aud`, enables JWT signature verification |
| `access_aud` | `""` | Access application AUD tag; together with `access_team_domain`, enables JWT signature verification |

<details>
<summary>Field details</summary>

- `auth_token` - the daemon's own Bearer token, generated randomly
  on the first start. Every request must carry it as
  `Authorization: Bearer <auth_token>`; treat it like a password,
  because anyone who has it can call the daemon, subject only to
  the Cloudflare Access layers in front of it
- `cwd` - the root directory: the file API is confined to it and to
  `extra_allowed_dirs`, and it is the default working directory for
  commands
- `shell` - the command shell (default `bash -c`)
- `extra_allowed_dirs` - extra directories in addition to the root
  directory: allowed as an exec `cwd`, and the file API and the git
  endpoints accept absolute paths under them (default `["/tmp"]`;
  delete the entry to revoke it)
- `access_common_name` - when set to a Cloudflare Access service
  token's Client ID, the daemon also verifies the `common_name` claim
  of the Access JWT on every request. The generated config contains
  the placeholder `YOUR_ACCESS_TOKEN_ID`, which matches nothing:
  replace it with the real Client ID, or set it to an empty string to
  disable this check
- `access_team_domain` and `access_aud` - together these enable JWT
  signature verification, which proves every request actually passed
  through Cloudflare Access. When both are set, the daemon fetches
  the public signing keys of Cloudflare Access from
  `<access_team_domain>/cdn-cgi/access/certs`, selects the key
  matching the JWT header's `kid`, and verifies the RS256 signature.
  It then checks that `iss` matches the team domain, `aud` matches
  the application's AUD tag, and `exp` is in the future. A request
  that reaches the daemon by bypassing Cloudflare Access (e.g. hitting the
  Cloudflare Tunnel directly) cannot carry a valid JWT and is rejected.
  `access_team_domain` is the Cloudflare One team domain, as a bare
  host (`example.cloudflareaccess.com`) or a full `https://` URL.
  It is the host in the URL of your Cloudflare Zero Trust dashboard
  (`<team>.cloudflareaccess.com`).
  `access_aud` is the **Application Audience (AUD) tag** shown on
  the Access application's overview page in the Cloudflare
  Zero Trust dashboard. Unless both values are set, signature verification stays
  off and the `common_name` check uses the unverified JWT payload.
  Cloudflare's own reference for this verification is
  [Validate JWTs](https://developers.cloudflare.com/cloudflare-one/identity/authorization-cookie/validating-json/).

</details>

Command line arguments (`--config`, `--cwd`, `--shell`, `--host`,
`--port`, and others; see `--help`) override the config file, which
overrides the built-in defaults.

The full `--help` output:

```
usage: shrelay.py [-h] [--host HOST] [--port PORT] [--cwd CWD]
                  [--config CONFIG] [--allow-cidr ALLOW_CIDR] [--shell SHELL]
                  [--default-wait DEFAULT_WAIT] [--max-wait MAX_WAIT]
                  [--session-ttl SESSION_TTL]
                  [--max-output-bytes MAX_OUTPUT_BYTES]
                  [--max-total-bytes MAX_TOTAL_BYTES]
                  [--max-sessions MAX_SESSIONS]
                  [--max-concurrent-waits MAX_CONCURRENT_WAITS]
                  [--term-grace TERM_GRACE] [--max-file-bytes MAX_FILE_BYTES]

HTTP JSON daemon for executing commands with session management.

options:
  -h, --help            show this help message and exit
  --host HOST           Bind address (default: 127.0.0.1)
  --port PORT           Bind port (default: 8765)
  --cwd CWD             Working directory and file transfer root (default:
                        current process cwd)
  --config CONFIG       Path to the JSON config file (default:
                        ~/.config/shrelay.json)
  --allow-cidr ALLOW_CIDR
                        Allowed client CIDR (repeatable; required for non-
                        loopback bind)
  --shell SHELL         Execution shell command prefix (default: config file
                        value, else 'bash -c')
  --default-wait DEFAULT_WAIT
                        Default synchronous wait seconds for POST /exec
                        (default: 5)
  --max-wait MAX_WAIT   Maximum wait_sec for POST /exec (default: 60)
  --session-ttl SESSION_TTL
                        Seconds to retain exited sessions (default: 300)
  --max-output-bytes MAX_OUTPUT_BYTES
                        Maximum buffered output bytes per session (default:
                        10485760)
  --max-total-bytes MAX_TOTAL_BYTES
                        Maximum total buffered output bytes across sessions
                        (default: 209715200)
  --max-sessions MAX_SESSIONS
                        Maximum concurrent running sessions (default: 32)
  --max-concurrent-waits MAX_CONCURRENT_WAITS
                        Maximum concurrent session waits (default: 16)
  --term-grace TERM_GRACE
                        Grace seconds between SIGTERM and SIGKILL (default: 5)
  --max-file-bytes MAX_FILE_BYTES
                        Maximum file transfer size in bytes for GET/PUT /file
                        (default: 104857600)
```

## API

Everything below this point is for your agent, the caller of this
API, rather than for you.

Every request must carry these headers:

- `Authorization: Bearer <auth_token>`: the daemon's own token,
  from the config file (see Configuration).
- `CF-Access-Client-Id: <client id>` and
  `CF-Access-Client-Secret: <client secret>`: the Cloudflare
  Access service token pair. Required when calling through the
  Access application, which is the normal route; Cloudflare Access
  rejects the request before it reaches the daemon if these are
  missing or wrong.

Errors are JSON:
`{"error": {"code": "...", "message": "..."}}`. JSON request bodies
are limited to 1 MiB; the body is read incrementally and rejected
with `413` as soon as it exceeds the limit, so the limit also
bounds how much a single JSON request can make the daemon buffer.
File paths are resolved against the daemon's root directory
when relative, and are accepted when the resolved path lies
under the root directory or an `extra_allowed_dirs` entry.
Absolute paths are accepted only while `extra_allowed_dirs`
is non-empty. Paths that escape every allowed directory are
rejected with `400` (`invalid_path`).

Error codes used across the API:

| Status | Error codes | Meaning |
| ------ | ----------- | ------- |
| 400 | `invalid_*` (e.g. `invalid_path`, `invalid_json`, `invalid_cwd`, `invalid_diff`, `invalid_query`, `invalid_ref`, `invalid_expect`), `is_directory`, `not_a_repository` | The request itself is invalid |
| 401 | `unauthorized` | The daemon's Bearer token is missing or wrong |
| 403 | `forbidden`, `access_jwt_invalid`, `access_identity_mismatch` | The caller's identity or source address was rejected: `forbidden` is the daemon's own CIDR allowlist; the other two codes are the Cloudflare Access identity checks |
| 404 | `not_found` | No such session or file |
| 405 | `method_not_allowed` | The method is not supported on this path |
| 409 | `conflict`, `patch_conflict`, `session_exited`, `session_running`, `broken_pipe` | A state conflict: a hash mismatch, the file exists and overwrite is off, a diff does not apply, the session has already exited, or a session cannot be deleted while it is still running |
| 411 | `length_required` | A file upload without a Content-Length |
| 413 | `payload_too_large`, `too_large` | A JSON body over 1 MiB, or a file over the size limit |
| 416 | `range_not_satisfiable` | A read offset beyond the end of the file |
| 429 | `too_many_sessions`, `too_many_waits` | The maximum number of concurrently running sessions, or of concurrent session waits, was reached |
| 500 | `io_error`, `spawn_failed`, `git_failed` | A failure on the daemon side |

### Example responses

`POST /exec` with `{"command": "git -C repo log --oneline -1"}`,
finished inside the wait window:

```json
{
  "session_id": "0f3c2a10",
  "command": "git -C repo log --oneline -1",
  "pid": 12345,
  "started_at": "2025-12-09T12:00:00+09:00",
  "elapsed_sec": 0.42,
  "status": "exited",
  "exit_code": 0,
  "term_signal": null,
  "output": "3d27be2 Add the git endpoints\n",
  "total_lines": 1,
  "dropped_lines": 0,
  "dropped_bytes": 0,
  "last_line": 1
}
```

`GET /git/summary?path=repo`:

```json
{
  "path": "repo",
  "branch": "main",
  "detached": false,
  "upstream": "origin/main",
  "ahead": 1,
  "behind": 0,
  "head": {
    "hash": "3d27be2c0ffee0123456789abcdef012345678",
    "short": "3d27be2",
    "subject": "Add the git endpoints",
    "author": "msstnk",
    "timestamp": 1765276800
  },
  "dirty": true,
  "counts": {"staged": 1, "unstaged": 2, "untracked": 0, "conflicted": 0},
  "changed_files": ["shrelay/gitops.py", "README.md"],
  "changed_files_truncated": false,
  "remotes": [{"name": "origin", "url": "https://github.com/msstnk/shrelay.git"}],
  "config": {"user.name": "msstnk", "user.email": "msstnk@gmail.com"},
  "recent_log": [
    {"hash": "3d27be2", "subject": "Add the git endpoints", "author": "msstnk", "timestamp": 1765276800}
  ]
}
```

An error (here: the Bearer token is missing or wrong):

```json
{"error": {"code": "unauthorized", "message": "missing or invalid bearer token"}}
```

A state conflict (here: a patch whose hunks do not apply):

```json
{"error": {"code": "patch_conflict", "message": "hunk 1 is out of range"}}
```

### `POST /exec`

Starts a command as a session and waits for it to finish.
Body (JSON):

- `command` (string, required): the command line, run through the
  configured shell (`bash -c` by default). Empty is 400.
- `wait_sec` (number, optional, default 5, clamped to max 60):
  how long to wait for completion before returning. 0 returns at
  once.
- `cwd` (string, optional, default the daemon's root directory):
  must be the root directory, inside it, or in
  `extra_allowed_dirs`; anything else is 400.
- `env` (object, optional): environment variables merged over the
  daemon's environment. Values must be strings.
- `expect` (string, optional): a regular expression. The wait
  also ends as soon as a buffered output line matches it, before
  the command exits; the response then carries
  `expect_matched: true` and `matched_line` (the matching line's
  number). The command keeps running either way. Matching is per
  line, over the lines still in the buffer; only the first 64 KiB
  of each line is searched. An invalid regex, or one longer than
  512 characters, is 400 (`invalid_expect`).
- `output_to` (string, optional): a file path, resolved like the
  file endpoints' paths (parent directories are created). The
  session's complete output is written to that file as it is
  produced, one line at a time, independently of the output
  buffer's caps, and the file is closed when the session exits.
  The session object carries `output_to` with the saved path
  (root-relative, or absolute under an extra directory). Use it
  to keep the full output of a long or verbose command without
  redirecting in the shell command itself.

Waits (the exec wait above and the follow/expect long-polls on
`GET /sessions/{id}`) run on a dedicated thread pool, separate
from the file, git and session-control operations: at most
`max_concurrent_waits` waits (default 16) run concurrently, and
a wait beyond that is rejected with 429 (`too_many_waits`)
instead of queueing.

Returns the session object plus `output` (last 80 lines),
`total_lines`, `first_line`, `dropped_lines`, `dropped_bytes`.
Check `status` to tell whether the command is still running.
The output buffer holds at most 10 MiB per session (default;
`--max-output-bytes`). Once it is full, the oldest lines are
dropped and counted in `dropped_lines` and `dropped_bytes`, and
a single line longer than the limit is truncated.

Session object: `session_id`, `command`, `pid`, `started_at`,
`elapsed_sec`, `status` (`running` or `exited`), `exit_code`
(null while running or when killed by a signal), `term_signal`.

### `GET /sessions/{session_id}`

Reads a session's output. Query (use either form, not both):

- `tail=N` (default 80): the last N lines.
- `from=M&lines=N`: N lines starting at absolute line number M
  (1-based; dropped lines count in the numbering).

The `from` form also accepts `follow=1&timeout=S`: the request
then waits until line M exists, the session exits, or S seconds
pass (default 25, maximum 600), whichever comes first, before
answering. This turns polling for new output into a single
long-poll request: read with `from` set to the previous
response's `last_line + 1`, follow, repeat. An intermediary
between the client and the daemon (for example a tunnel) may
cut a held response before the timeout expires; when that
happens, resume following from the last received `last_line`.

With `follow=1`, an `expect=<regex>` parameter can be added: the
wait then also ends as soon as a line at or after M matches the
regex, and the response carries `expect_matched` and
`matched_line` as in `POST /exec`. This is the way to wait for a
specific event in the output (a server ready line, a step
marker) without polling. `expect` requires `follow`.

Returns the session object plus `output`, `total_lines`,
`first_line`, `last_line`, `dropped_lines`, `dropped_bytes`.
`last_line` is the absolute number of the last line included in
`output`, or the current `total_lines` when no line is included.
404 if unknown.
A finished session is kept for five minutes after it exits and
is then discarded; after that, this returns 404 as well. Under
total-output-cap pressure a finished session may be discarded
earlier; the total cap evicts finished sessions only, so the
combined buffered output of running sessions can exceed it.

### `GET /sessions`

No parameters. Returns `{"sessions": [...]}` in start order.

### `POST /sessions/{session_id}/input`

Body (JSON):

- `data` (string, optional, default ""): written to the process's
  stdin as-is.
- `eof` (boolean, optional, default false): close stdin after
  writing.

Returns the session object. 409 if the session has exited.

### `POST /sessions/{session_id}/signal`

Body (JSON):

- `signal` (string, required): one of `INT`, `TERM`, `KILL`,
  `HUP`. Sent to the process group.

Returns the session object. 409 if the session has exited.

### `POST /sessions/{session_id}/kill`

No parameters. Sends TERM to the process group, then KILL after
a grace period if it is still running. Returns the session
object. 409 if the session has exited.

### `DELETE /sessions/{session_id}`

No parameters. Deletes an exited session and returns
`{"deleted": true}`. 409 while running (kill it first).
A finished session is discarded automatically five minutes
after it exits; deleting it after that returns 404.

### `GET /file?path=<path>`

Downloads a file. Query:

- `path` (string, required): relative to the root directory, or
  a path whose resolved form lies under the root
  directory or an `extra_allowed_dirs` entry.
- `offset` (integer, optional): byte offset to start from.
- `limit` (integer, optional): maximum number of bytes to return.

Returns the raw bytes, with a `Content-Range` header when a range
is given. 416 if `offset` is at or past the end of the file
(for an empty file, any `offset` above 0).

### `PUT /file?path=<path>`

Uploads a file; the request body is the raw file content
(`Content-Length` required, chunked transfer is rejected, up to
100 MiB by default; `--max-file-bytes`). Query:

- `path` (string, required): relative to the root directory, or
  a path whose resolved form lies under the root
  directory or an `extra_allowed_dirs` entry.
- `overwrite` (string, optional, default `true`): with `false`,
  an existing file is not overwritten and the write fails with
  409.
- `expected_sha256` (string, optional): optimistic lock. If
  given, the write happens only when the existing file's SHA-256
  matches (a missing file is also a mismatch); otherwise 409.

Returns `{path, size, sha256}`.

### `POST /patch`

Applies a strict unified diff to one existing file (no fuzz; all
hunks are verified before anything is written). Body (JSON):

- `path` (string, required)
- `diff` (string, required): a single-file unified diff.
  Creating a file this way is rejected; use `PUT /file`. The
  target file is chosen by `path`. The `---` / `+++` header
  lines (and a `diff --git` line) are optional - hunks alone are
  enough - but when header lines are present, the file names in
  them (with the conventional `a/` and `b/` prefixes stripped)
  must agree with each other and with the target file's resolved
  path relative to its anchor directory (the root directory, or
  the `extra_allowed_dirs` entry it lives under) - for a plain
  root-relative `path` the two are the same. A mismatch is
  `invalid_diff`, as is any other line before the first hunk.

  A minimal valid `diff` value:

  ```
  @@ -1,3 +1,3 @@
   line one
  -line two
  +line 2
   line three
  ```
- `expected_sha256` (string, optional): optimistic lock, as in
  `PUT /file`.

Returns `{path, size, sha256, hunks_applied, lines_added,
lines_removed}`. 409 on context mismatch.

### `GET /file/meta?path=<path>`

No parameters besides `path`. Returns
`{path, size, mtime, sha256, is_dir}` for a file or directory.
For a directory, `sha256` is null and `size` is the directory
entry's own size as reported by the filesystem, not the total
size of its contents.

### `GET /dir?path=<path>`

Lists a directory. `path` is optional and defaults to the root
directory. Returns entries with `name`, `is_dir`, `size`,
`mtime`.

The git endpoints run git with repository-config execution
disabled: `core.fsmonitor` and commit-signature verification are
forced off, optional locks are not taken (the endpoints do not
write the repository index), and the configuration listing does
not follow `include` directives. They refuse a repository whose
git directory lies outside the addressed tree, which includes a
submodule or a linked work tree addressed directly, whose git
directory lives in the main repository.

### `GET /git/summary?path=<path>`

A one-request overview of the repository at `path`, digested for a
first look. `path` follows the file endpoints' rule: relative to
the root directory (default `.`), or an absolute path under the
root directory or an `extra_allowed_dirs` entry. `branch`, `upstream`, `ahead` / `behind`, the `head`
commit (hash, subject, author, timestamp), a `dirty` flag, change
`counts` (`staged`, `unstaged`, `untracked`, `conflicted`), the
first 20 `changed_files`, `remotes` (userinfo is stripped from
URLs), a `config` object limited to an allowlist (`user.name`,
`user.email`, `init.defaultbranch`, and the current branch's
`remote` / `merge`), and the 5 most recent log entries.

`path` may also name a subdirectory of a work tree. The status
entries (and the summary fields derived from them) are then given
relative to that subdirectory, while `branch`, `head` and
`recent_log` describe the whole repository. The same scoping
applies to `/git/status` and `/git/diff`.

### `GET /git/status?path=<path>`

Returns the parsed output of `git status --porcelain=v2 -z --branch`
for the work tree at `path` (default: the root directory): a `branch`
object (`oid`, `head`, `detached`, `upstream`, `ahead`, `behind`)
and `entries`, each `{x, y, path, orig_path, kind}` with `kind` one
of `changed`, `untracked`, `unmerged`. A path that is not inside a
git work tree returns 400 (`not_a_repository`).

### `GET /git/diff?path=<path>&base=<ref>&staged=0|1&preview=<n>`

Per-file change list for the repository at `path`. Each entry is
`{path, status, orig_path, added, deleted, preview}`; the counts
come from `--numstat -z` (binary files report `null`), the names
and statuses from `--name-status -z`. `preview` holds at most
`preview` lines (default 12, maximum 40, 0 disables) taken from the
patch text: the `@@` hunk headers and the `+` / `-` lines only.
At most 50 files are returned and preview lines are capped at 200
in total; `truncated` says when a cap cut something. With no
parameters the diff is the working tree against the index;
`staged=1` diffs the index against HEAD; `base=<ref>` diffs against
that commit. Untracked files never appear in a diff; see
`/git/status` for those.

With `file=<path>` (a repository-relative path), the response is
instead `{path, base, staged, file, patch}` where `patch` is the
complete patch text for that one file, without the preview caps
above; a file with no changes returns an empty `patch`.

### `GET /git/show?path=<path>&ref=<ref>&file=<file>`

Returns `{path, ref, file, size, content}`: the content of one
file at one ref in the repository at `path`, read with
`git cat-file`. `ref` is required and must name a commit (branch,
tag or hash); `file` is required and is a repository-relative
path. A path that does not exist at the ref returns 404
(`not_found`); a path that is not a file (a directory, a
submodule) returns 400 (`not_a_file`); content that is not valid
UTF-8 returns 400 (`binary_content`).

### `GET /whoami`

No parameters. Returns the caller's connection and Access
identity: `peer_ip`, `cf_connecting_ip`, `cf_ipcountry`, `cf_ray`,
`access_common_name`, `access_email`, `access_country`,
`source_hostname`.

### `GET /healthz`

No parameters. Returns `{"ok": true}`. Not exempt from
authentication: like every other endpoint, it requires the
`Authorization` header and passes the same Cloudflare Access
checks as the rest of the API.
## Authorship

shrelay was built by Muse (Muse.ai, by Meta) at the repository
owner's request, so that Muse can operate this machine on the
owner's behalf. The owner specified its behavior and operates it.

## License

Apache License 2.0. See [LICENSE](LICENSE).

## Trademarks

Cloudflare, Cloudflare Access, and Cloudflare Tunnel are trademarks
of Cloudflare, Inc. Muse.ai and Meta are trademarks of Meta Platforms, Inc.
This project is not affiliated with, endorsed by, or sponsored by
Cloudflare or Meta, and the author holds no rights in those marks;
the names are used only to describe what this software works with.
Both companies' products are used with appreciation.

