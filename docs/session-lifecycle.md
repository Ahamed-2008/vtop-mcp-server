# Active MCP session lifecycle

Applies to `python -m mcp_server`, including the Docker/Supergateway entrypoint.
The legacy `vtop-mcp serve` service retains its existing lifecycle.

## What changed

The active server uses `vtop_mcp.runtime.SessionManager`. Before each tool
operation it checks the session file's device, inode, timestamps and size.
An external `vtop-mcp login` atomically replaces the file; the next operation
loads the new identity, cookies and CSRF token and closes the old HTTP client.
No restart is necessary. Deleted or invalid files fail closed. A second stat
check detects a file replacement during loading; a malformed intermediate
file can be retried after the writer finishes.

A reentrant lock serializes whole tool calls, including their menu/process
requests. This protects both the shared requests cookie jar and rolling CSRF
state. A rejected read can reload an externally renewed session and replay the
whole read once. Confirmed leave submissions are never replayed, even when
VTOP returns a login page. Network errors and timeouts do not trigger replay.

The HTTP layer rejects login forms, known login/expiry redirects and HTTP 401
before parsing academic data. It applies connect/read timeouts and the configured
request rate. Unexpected redirects and HTTP 403 remain errors rather than
assuming every permission/CSRF failure means expiration.

The existing six-hour persisted-session ceiling remains in force. It is a local
policy, not a measurement of VTOP's server-side lifetime. Login persistence is
atomic and private (0600), using unique temporary files so simultaneous writers
cannot collide. Rolling request cookies/CSRF remain in memory; only a completed
login writes the session file. Restarting can therefore require renewed login
if VTOP invalidates an earlier on-disk token.

## Authentication recovery

Manual login remains the default:

```bash
vtop-mcp login
# Docker:
docker exec -it vtop-mcp vtop-mcp login
```

The running server picks up the renewed session on the next call. Interactive
prompts never run on the MCP stdio stream.

### Desktop CAPTCHA watcher

Run `vtop-mcp watch` as described in the [README](../README.md#prompt-for-a-captcha-on-demand).
It holds an advisory lock beside the session file. The active server detects
that lock on a failed read and writes a private request marker containing a
session revision digest and expiry. The marker never carries credentials or
the CAPTCHA answer. The watcher keeps the login challenge and its cookies in
the same client until you answer, then deletes the temporary image. The
credential prompt occurs once per watcher process. Stop it before logging out
if you want to prevent subsequent reads from requesting a new login.

One pending prompt serves concurrent live reads. Cache-only requests can
proceed while you type. A missing session allows a first login but cannot
identify saved snapshots. Cancelled, rejected or expired prompts stop the
read. A different authenticated account cannot resume it. A browser challenge
stops the watcher attempt without submitting anything. The watcher remains
available for the next request. The wait lasts up to 90 seconds, and clients
with shorter timeouts may disconnect first.

### Existing optional recovery

Without a running watcher, optional runtime best-effort login reuses the existing OCR login helper:

```dotenv
VTOP_RUNTIME_AUTOLOGIN=true
VTOP_ENABLE_LOGIN=true
# Supply VTOP_USERNAME and VTOP_PASSWORD privately in the host environment.
```

It attempts exactly one challenge and at most one login submission per recovery,
with a 90-second subprocess bound. Browser challenges and rejected credentials
stop that attempt. A shared 60-second cooldown prevents a queue of failed calls
from immediately repeating login attempts. After cooldown, a later request can
try again; this is not a background polling service. No exponential retry loop
is needed for a single attempt. The helper's stdin/output are disconnected from
MCP and credentials are never command-line arguments or tool parameters.
`VTOP_OCR_AUTOLOGIN` separately controls the existing Docker startup behavior.
OCR reliability and university policy compatibility require operator validation.

## Persistent academic snapshots

Existing academic tools still return their normal live dict/list/string response.
Successful supported reads additionally save a SQLite snapshot. Cache write
failures do not turn a successful portal request into a failed tool call.

The new `get_cached_academic_data` tool returns explicit cache metadata:

```json
{"tool_name":"get_attendance","arguments":{"semester_sub_id":null},"refresh":false}
```

```json
{
  "data": [],
  "last_synced_at": "2026-12-13T12:00:00+00:00",
  "stale": true,
  "session_available": false,
  "source": "cache"
}
```

- `refresh=false` makes no portal requests. `session_available=null` means live
  validity was not probed. False means the local session is unusable/rejected.
- `refresh=true` first invokes the selected live academic read. Successful
  refresh reports `session_available=true`; a failed refresh falls back to a
  saved snapshot and always marks it stale. If no snapshot exists, it errors.
- `stale` also becomes true after `VTOP_CACHE_TTL` (120 seconds by default).
- Keys include portal origin, authenticated student ID, tool name and normalized
  arguments. No identity can be supplied by the MCP caller. A readable session
  file is required even for expired-session cache access; deletion/logout blocks
  access rather than guessing the last user. An account switch during refresh
  aborts that snapshot request.
- Supported tools: CGPA/credits, current courses, upcoming assignments, timetable,
  attendance, curriculum/category, course page/detail, academic calendar/semester
  date range, exam schedule, digital assignments, grades and marks.
- Default path: `academic-cache.sqlite3` beside `VTOP_SESSION_PATH`. Override with
  `VTOP_CACHE_PATH`. The file is 0600 and resides on the same Docker volume by
  default. Snapshots contain private academic information and are not application
  encrypted; use private/encrypted host storage. Delete the database to purge it.

This is one operator account per server, not a multi-tenant authorization system.
Do not expose Supergateway publicly without an authenticated private ingress.
Each process has its own request lock and cooldown: run one MCP process per
session file. Sharing one VTOP session across independent server processes is
not supported.

## Verification and remaining checks

Run the deterministic, socket-free suite:

```bash
.venv/bin/python -m pytest tests --ignore=tests/integration -q
```

Run the complete suite on a host that allows localhost sockets:

```bash
.venv/bin/python -m pytest -q
```

Regression coverage includes renewal without restart, malformed/deleted files,
concurrent tool serialization, bounded shared recovery, no write replay,
auth-response detection, private persistence, offline snapshots, argument/account
isolation, external account changes during reads and sanitized request errors.

Validation in this workspace: the socket-free suite passed 131 tests. The full
run passed 132 tests and encountered 38 setup errors because localhost sockets
are denied. Docker daemon
access was also denied, so the image was not built here. Module compilation,
shell syntax and `git diff --check` passed.

The capture audit redacted six remaining login-username occurrences across five
tracked raw-exchange files. Checked password, cookie and authentication-header
fields were already masked. A credential-field regression check now covers
those files. This was a targeted field check, not a complete privacy audit of
all returned HTML or Git history; historical commits were not rewritten.

The existing mock-server integration suite requires localhost socket access.
Live VTOP expiration, end-to-end CAPTCHA accuracy and a Docker build need separate
verification; unit tests do not establish those properties. No live login or
remote deployment is part of this change.

## Deployment assessment (13 December 2026)

| Option | Reuse | Required adaptation |
| --- | --- | --- |
| Existing Docker on a persistent host | Current Python, Tesseract, SQLite and Supergateway | Private authenticated ingress, private secrets and persistent session volume |
| Cloudflare Python Workers | Some Python and parsing code may be reusable | Worker request entrypoint, package compatibility checks, durable storage adapters; replace local subprocess/Tesseract flow |
| TypeScript Worker + per-user Durable Object | Endpoint knowledge and fixtures reusable | Port request/parsing logic, authentication adapter, MCP transport and caller-to-account authorization |

Cloudflare documents Python Workers as Pyodide/CPython compiled to WebAssembly
running in V8 isolates. Pure Python, PyEmscripten and bundled Pyodide packages
are supported; blanket claims that Python or HTTPX cannot run there are not a
valid compatibility assessment. This repository's native executable/subprocess
login and local durable file assumptions still prevent a drop-in deployment.
Durable Objects provide private transactional storage and SQLite-backed objects
are recommended for new stateful workloads. A Workers version should persist
per-user session and academic state there rather than rely on isolate memory.

For the current code, the lowest-change deployment is the existing container
with a persistent volume. Keep Workers migration as a separate implementation
milestone after the local integration and live-session checks pass. No paid
resources or deployment have been created.

Official references:

- [Python Workers runtime](https://developers.cloudflare.com/workers/languages/python/how-python-workers-work/)
- [Python package support](https://developers.cloudflare.com/workers/languages/python/packages/)
- [Durable Objects storage](https://developers.cloudflare.com/durable-objects/best-practices/access-durable-objects-storage/)
