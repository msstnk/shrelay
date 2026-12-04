# shrelay

shrelay is a personal backdoor for your own Linux machine: a small HTTP
JSON daemon that executes shell commands and transfers files on the host
it runs on. It exists so that its owner (and his AI assistant) can work
on the machine remotely.

It is designed to be exposed only through Cloudflare Access. The daemon
binds to 127.0.0.1 by default and is meant to sit behind cloudflared,
with a Cloudflare Access service token as the outer authentication layer
and the daemon's own Bearer token as the inner layer. Do not run it
without the Access layer in front: that is not recommended, and if the
Bearer token leaks, anyone can execute arbitrary commands as your
user, with no second barrier left.

## Features

- Execute shell commands remotely and read their output, including
  long-running commands: send input, send signals, or stop them
  while they run.
- Upload, download, and patch files inside one directory tree you
  choose; nothing outside that tree is reachable through the file
  API.
- List directories and inspect file metadata (size, modification
  time, SHA-256).
- Sessions keep the output of finished commands for five minutes,
  so a result can be picked up after the call that started it.
- Two authentication layers (Cloudflare Access service token and
  the daemon's own Bearer token), with an optional check that pins
  the Access identity to one service token.
- The daemon runs with no-new-privileges set, so commands it runs
  cannot gain root through sudo.


## Configuration

The daemon's first start creates `~/.config/shrelay.json` (mode 600)
with a randomly generated `auth_token` and then exits, so the file
can be edited before the daemon serves anything. Every later start
finds the file in place and starts serving. Every request must carry it as
`Authorization: Bearer <auth_token>`. The same file holds:

- `cwd` - the root directory: the file API is confined to it, and it is
  the default working directory for commands
- `shell` - the command shell (default `bash -c`)
- `extra_allowed_dirs` - extra directories allowed as an exec `cwd`
  in addition to the root directory (default `["/tmp"]`; delete the
  entry to revoke it)
- `access_common_name` - when set to a Cloudflare Access service
  token's Client ID, the daemon also verifies the `common_name` claim
  of the Access JWT on every request. The generated config contains
  the placeholder `YOUR_ACCESS_TOKEN_ID`, which matches nothing:
  replace it with the real Client ID, or set it to an empty string to
  disable this check
- `access_team_domain` and `access_aud` - when both are set, the
  daemon verifies the Access JWT itself before trusting any claim:
  the RS256 signature is checked against the signing keys published
  at `<access_team_domain>/cdn-cgi/access/certs` (the JWT header's
  `kid` selects the key), and `iss`, `aud` and `exp` must match the
  team domain, the Access application's Application Audience (AUD)
  tag, and the current time. `access_team_domain` is the Cloudflare
  One team domain, as a bare host (`example.cloudflareaccess.com`)
  or a full `https://` URL. Unless both values are set, signature
  verification stays off and the `common_name` check uses the
  unverified JWT payload

Command line arguments (`--config`, `--cwd`, `--shell`, `--host`,
`--port`, and others; see `--help`) override the config file, which
overrides the built-in defaults.

## Setup and running

Requires Linux, Python 3.12+, and uv, plus a Cloudflare Access
application (with cloudflared) in front of the daemon.

1. Issue a dedicated service token for shrelay in Cloudflare Access.
   Do not share one service token between applications. In the
   Access application for the daemon's hostname, add a policy that
   specifies that service token with the action "Service Auth". The
   token's Client ID is shown on the Service Token page; that is the
   value for `access_common_name` in the daemon config.
2. Start the daemon once:

   ```
   uv run -m shrelay --cwd ~/work
   ```

   The first start only creates `~/.config/shrelay.json` with a
   generated `auth_token` and exits again.
3. Edit `shrelay.json`: write the Client ID from step 1 into
   `access_common_name`, so the common_name check (see Configuration)
   is enabled, and add `access_team_domain` and `access_aud` if you
   want JWT signature verification. Then start the daemon again; it
   now binds 127.0.0.1:8765 and serves. If you did not note the
   Client ID in step 1, skip that part for now: step 5 shows the
   same value.
4. Tell Muse: "Set up a custom connector for my shrelay daemon
   (https://github.com/msstnk/shrelay)." Giving Muse the repository
   URL lets it read what shrelay is instead of having to ask.
   Muse starts the custom connector setup and shows a secure entry
   page; enter the `auth_token` from `shrelay.json` there. The token
   is stored as the connector credential and is not pasted into chat.
5. Once Muse can call the daemon, its access log in your terminal
   shows the Access service token's Client ID
   (`access_common_name=...`). If you skipped step 3, write that
   value into `shrelay.json` now and restart the daemon. If the
   value in the config is wrong, requests are rejected instead and
   the daemon log's access-denied line shows the presented
   `common_name`, which is the same value.

Run the daemon only while you are supervising the machine. It is not
a system service and is not meant to run unattended.

## Using it with Muse

The setup above names a concrete agent, Muse (Muse.ai), and
using it that way has two practical consequences:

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

For what the daemon can do, see the API section above.

## Security notes

- This is a backdoor by design. Anyone who passes both authentication
  layers can execute arbitrary commands as your user. Treat the
  Bearer token and the Access service token secret as equivalent to
  your account password; the config file that holds the Bearer token
  must stay mode 600.
- Never expose the daemon directly to the internet. The Cloudflare
  Access layer is not an optional extra. The
  daemon binds to loopback unless `--allow-cidr` is given together
  with a non-loopback `--host`.
- The daemon sets PR_SET_NO_NEW_PRIVS, so commands cannot gain
  privileges through sudo or setuid binaries. Everything else runs
  with your full user privileges.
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

## Authorship

shrelay was built by Muse (Muse.ai, by Meta) at the repository
owner's request, so that Muse can operate this machine on the
owner's behalf. The owner specified its behavior and operates it.

## License

MIT. See [LICENSE](LICENSE).

## API

Everything below this point is for your agent, the caller of this
API, rather than for you.

Every request must carry these headers:

- `Authorization: Bearer <auth_token>`: the daemon's own token,
  from the config file (see Configuration).
- `CF-Access-Client-Id: <client id>` and
  `CF-Access-Client-Secret: <client secret>`: the Cloudflare
  Access service token pair. Required when calling through the
  Access application, which is the normal route; Cloudflare
  rejects the request before it reaches the daemon if these are
  missing or wrong.

Errors are JSON:
`{"error": {"code": "...", "message": "..."}}`. JSON request bodies
are limited to 1 MiB. File paths are relative to the daemon's root
directory; paths that escape it are rejected.

### `GET /healthz`

No parameters. Returns `{"ok": true}`.

### `GET /whoami`

No parameters. Returns the caller's connection and Access
identity: `peer_ip`, `cf_connecting_ip`, `cf_ipcountry`, `cf_ray`,
`access_common_name`, `access_email`, `access_country`,
`source_hostname`.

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

Returns the session object plus `output` (last 80 lines),
`total_lines`, `first_line`, `dropped_lines`, `dropped_bytes`.
Check `status` to tell whether the command is still running.

Session object: `session_id`, `command`, `pid`, `started_at`,
`elapsed_sec`, `status` (`running` or `exited`), `exit_code`
(null while running or when killed by a signal), `term_signal`.

### `GET /sessions`

No parameters. Returns `{"sessions": [...]}` in start order.

### `GET /sessions/{session_id}`

Reads a session's output. Query (use either form, not both):

- `tail=N` (default 80): the last N lines.
- `from=M&lines=N`: N lines starting at absolute line number M
  (1-based; dropped lines count in the numbering).

Returns the session object plus `output`, `total_lines`,
`first_line`, `dropped_lines`, `dropped_bytes`. 404 if unknown.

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

### `GET /file?path=<path>`

Downloads a file. Query:

- `path` (string, required): relative to the root directory.
- `offset` (integer, optional): byte offset to start from.
- `limit` (integer, optional): maximum number of bytes to return.

Returns the raw bytes, with a `Content-Range` header when a range
is given. 416 if `offset` is past the end of the file.

### `PUT /file?path=<path>`

Uploads a file; the request body is the raw file content
(`Content-Length` required, chunked transfer is rejected). Query:

- `path` (string, required): relative to the root directory.
- `expected_sha256` (string, optional): optimistic lock. If
  given, the write happens only when the existing file's SHA-256
  matches (a missing file is also a mismatch); otherwise 409.

Returns `{path, size, sha256}`.

### `GET /file/meta?path=<path>`

No parameters besides `path`. Returns
`{path, size, mtime, sha256, is_dir}` for a file or directory.

### `GET /dir?path=<path>`

Lists a directory. `path` is optional and defaults to the root
directory. Returns entries with `name`, `is_dir`, `size`,
`mtime`.

### `POST /patch`

Applies a strict unified diff to one existing file (no fuzz; all
hunks are verified before anything is written). Body (JSON):

- `path` (string, required)
- `diff` (string, required): a single-file unified diff.
  Creating a file this way is rejected; use `PUT /file`.
- `expected_sha256` (string, optional): optimistic lock, as in
  `PUT /file`.

Returns `{path, size, sha256, hunks_applied, lines_added,
lines_removed}`. 409 on context mismatch.
