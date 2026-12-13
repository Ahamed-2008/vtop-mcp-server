# vtop-mcp-server

A secure **Model Context Protocol (MCP)** server that gives an AI assistant a
structured interface to **the authenticated student's own VIT
VTOP account**.

- **Read-mostly.** Academic tools read data; the active server also exposes
  `submit_leave`, which writes only with explicit `confirm=True` and is never
  automatically replayed.
- **Interactive login by default.** Use `vtop-mcp login` for CAPTCHA login.
  Optional best-effort runtime OCR login is disabled by default; browser
  challenges and rejected login attempts fall back to manual login.
- **Own-account only.** Every data request is bound to the session's
  `authorizedID`, which is extracted from VTOP itself and can never be
  supplied by a caller.
- **Grounded in real VTOP responses.** Parsers are built against sanitized
  captures of the live site (`tests/fixtures/*.html`). They never invent data
  that VTOP does not provide (e.g. VTOP's current-credits endpoint has no GPA;
  the CGPA tool omits it).

## Legacy tools (`vtop-mcp serve`)

| Tool | Returns |
| --- | --- |
| `get_academic_summary` | CGPA, earned/required credits, semester label, courses with attendance |
| `get_cgpa` | Current CGPA, earned credits, total credits required |
| `get_current_courses` | Course code, name, type, attendance %/remark per course |
| `get_attendance` | Per-course attendance percentages + remarks (reuses cached course data) |
| `get_marks` | Marks availability report (captured endpoint exposes attendance/remarks only) |
| `get_assignments` | Upcoming digital assignments (course, title, last date) |
| `get_events` | Scheduled events grouped by day (title, category, date, organizer) |
| `get_feedback` | Last five feedback entries (feedback, category, status) |
| `get_proctor_message` | Dashboard proctor message, if any |
| `get_session_status` | Whether a valid authenticated session exists |

All tools take no arguments and are idempotent. Errors are returned as JSON-RPC
errors with a stable code (e.g. `AUTHENTICATION_REQUIRED`, `SESSION_EXPIRED`,
`VTOP_UNAVAILABLE`) in `error.data`.

## Requirements

- Python 3.11+ (developed on 3.14)
- An internet connection to `https://vtop.vit.ac.in` (or `VTOP_BASE_URL`)

## Install

```bash
python -m venv .venv
.venv/bin/pip install -e .
```

## Authenticate (one time; manual CAPTCHA)

```bash
vtop-mcp login            # prompts username + hidden password, shows CAPTCHA image
```

The CAPTCHA image is written to a 0600 temp file and auto-opened if
`xdg-open`/`open` is available (use `--no-open` otherwise). You type the
characters you see; the value is never stored or logged. On success the session
(cookies + CSRF + `authorizedID`) is persisted to
`.vtop-session/session.json` with `0600` permissions.

## Run the MCP server

```bash
python -m mcp_server
```

This serves the second-generation tool surface (MCP **stdio**, mcp SDK 2.x
`MCPServer`) covering dashboard/academics/examinations/HRMS directory/hostel
leave and persistent academic snapshots. The legacy service layer still runs
under `vtop-mcp serve` and is kept for backward compatibility and its test suite.

The active server reloads renewed session files without restarting, serializes
multi-step requests, and can return saved academic data with freshness metadata
through `get_cached_academic_data`. See [session lifecycle and deployment notes](docs/session-lifecycle.md)
for recovery options, supported cached tools and limitations.

This serves MCP **stdio** — the standard transport used by Claude Desktop,
opencode, and others.

Example MCP client configuration (opencode / Claude Desktop):

```json
{
  "mcpServers": {
    "vtop": {
      "command": "/absolute/path/to/venv/bin/python",
      "args": ["-m", "mcp_server"],
      "cwd": "/absolute/path/to/vtop-mcp-server"
    }
  }
}
```

## Prompt for a CAPTCHA on demand

In a separate Linux or macOS terminal, run the following from the checkout
after installing the project in editable mode. Keep the terminal open.

```bash
export VTOP_SESSION_PATH="$PWD/.vtop-session/session.json"
vtop-mcp watch
```

Enter your username and password once per watcher process. If already set,
`VTOP_USERNAME` and `VTOP_PASSWORD` supply them instead. When a live read
needs a login, the watcher opens the image and waits for you to enter the
CAPTCHA in that terminal. Use `--no-open` to display only the file path.
A blank line cancels. Press Ctrl+C to stop watching.

The active server waits up to 90 seconds and retries the read once for the
same account. Set the MCP client timeout above that window plus network time.
During the wait, call `get_cached_academic_data` with `refresh=false` for a
previous snapshot. Browser verification requires separate manual login.

For Docker, run the watcher on the host using the bind mount below and the
same VTOP origin. Both processes need read/write access as the same user
on a filesystem that supports shared file locks. The watcher takes priority
over runtime OCR. Leave both OCR options disabled for manual entry only.

## Other commands

```bash
vtop-mcp status    # is there a session, and is it valid against VTOP?
vtop-mcp logout    # invalidate the in-memory session and delete the session file
```

## Docker deployment

Build and run the packaged server (Streamable HTTP on port 3000). Credentials
live in a local, gitignored `.env` and are injected at runtime — they are
**not** baked into the image.

```bash
# .env (gitignored) — a template is at .env.example
#   VTOP_USERNAME=...
#   VTOP_PASSWORD=...
#   VTOP_ENABLE_LOGIN=true

docker build -t vtop-mcp .
docker run -d --name vtop-mcp \
  -p 127.0.0.1:3000:3000 \
  --env-file ./.env \
  -v "$(pwd)/.vtop-session:/app/.vtop-session" \
  vtop-mcp
```

The container exposes the MCP server at `http://127.0.0.1:3000/mcp` (Streamable
HTTP transport). Remote access requires an authenticated private ingress; the
gateway itself does not isolate multiple users.

### Manual login in the Docker terminal

After rebuilding the image and recreating the container, run:

```bash
docker exec -it vtop-mcp vtop-mcp login
```

Chafa automatically draws the built-in CAPTCHA in the interactive terminal
before you type the answer. Use a wide terminal with a Unicode font for clarity.
This also works with `docker exec -it vtop-mcp vtop-mcp watch`. Redirected
output and `--no-open` skip terminal rendering. Browser challenges still
require a browser.

### Open a separate window on the host

Manual login is the default. The helper runs `vtop-mcp login` inside the container and
auto-opens each CAPTCHA image on the host as it appears:

```bash
./scripts/docker-login.sh        # then type the CAPTCHA at the terminal
```

The CAPTCHA temp files live in `.vtop-session/captcha/` (on the host, via the
shared volume) and are cleaned up when the helper exits. Requires an
`xdg-open`-capable Linux desktop (fallback prints the image path).
Re-run whenever the session expires (`vtop-mcp status` in the container shows
`session_valid=false`).
The running MCP server picks up the new session file without a restart.

## Configuration (environment variables)

All optional; defaults in parentheses.

| Variable | Purpose | Default |
| --- | --- | --- |
| `VTOP_BASE_URL` | VTOP origin (no trailing slash) | `https://vtop.vit.ac.in` |
| `VTOP_INITIAL_URL` | Auth entry page (path only) | `/vtop/open/page` |
| `VTOP_ENABLE_LOGIN` | Allow the interactive login flow | `true` |
| `VTOP_SESSION_PATH` | Where the session file is stored | `.vtop-session/session.json` |
| `VTOP_SESSION_TTL` | Legacy server TTL (s) after which a liveness probe is forced | `3600` |
| `VTOP_CACHE_TTL` | TTL (s) for cached read-only data | `120` |
| `VTOP_CACHE_PATH` | Active server's private SQLite academic snapshots | Beside the session file |
| `VTOP_RUNTIME_AUTOLOGIN` | Active server's bounded runtime login recovery | `false` |
| `VTOP_OCR_AUTOLOGIN` | Existing Docker startup OCR login attempt | `false` |
| `VTOP_TIMEOUT_CONNECT/READ/WRITE/POOL` | httpx timeouts (s) | `10/30/10/10` |
| `VTOP_RETRY_ATTEMPTS` | Transient-error retries (auth reqs never retried) | `2` |
| `VTOP_REQUEST_RATE` | Approx. max requests/sec toward VTOP | `2` |
| `VTOP_LOG_LEVEL` | `DEBUG/INFO/WARNING/ERROR/CRITICAL` | `INFO` |
| `VTOP_USERNAME` / `VTOP_CAPTCHA` | Non-interactive login (testing only) | unset |

**Never** put a password in `.env` or environment variables **that get committed
or baked into an image**. The container flow below keeps `.env` gitignored and
injects it at runtime only (`--env-file`); the image itself contains no
credentials.

## Security model

- **Interactive fallback.** Default recovery asks the operator to re-run
  `vtop-mcp login`. Opt-in runtime OCR makes one attempt, stops on a browser
  challenge or rejection, and uses a shared 60-second failure cooldown.
- **Secrets are never logged.** A logging `Redactor` masks CSRF tokens, UUIDs,
  cookies, `authorizedID`, the username, `Authorization`/`Cookie` headers, and
  CAPTCHA values. See `vtop_mcp/redaction.py`.
- **The session is the source of truth.** `authorizedID` and CSRF come from the
  bound session (extracted from VTOP), never from tool callers, so an MCP
  client cannot ask the server to act for another account.
- **Persistence is 0600 and expiring.** Session files are written with
  ownership-only permissions and have a hard 6‑hour maximum age.
- **Login may be disabled** with `VTOP_ENABLE_LOGIN=false`, in which case only a
  previously established session can be used.
- **Bounded requests.** The active server applies rate limiting and timeouts.
  An authentication-rejected read may be replayed once after session recovery;
  writes and transport failures are not automatically replayed.

## Development

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q
```

The test suite runs against a **mock VTOP server** (`mock_vtop/server.py`) that
reproduces the discovered auth flow (pre-login chain, manual CAPTCHA, session
cookies/CSRF) and serves the real sanitized fixtures. It is also runnable
standalone for manual testing:

```bash
.venv/bin/python -m mock_vtop.server    # http://127.0.0.1:8734 (captcha=K7M2P9)
```

## Layout

```
src/vtop_mcp/
  cli.py                  # serve / login / logout / status
  config.py               # env-driven settings
  errors.py               # stable, secret-free error codes
  redaction.py            # secret masking for logs
  logging_setup.py        # app logger + correlation ids
  metrics.py              # aggregate, privacy-conscious counters
  models/                 # typed pydantic outputs (VTOP-faithful)
  vtop/
    endpoints.py          # single source of truth for VTOP routes
    csrf.py              # token extraction/validation
    session.py           # session state + secure persistence
    client.py            # httpx client, CSRF-aware auth, expiry detection
    auth.py              # session manager (manual login, dispose)
    cache.py             # TTL cache scoped per authorizedID
    parsers/             # cgpa, courses, assignments, events, feedback, proctor
  services/academic.py    # service layer over client + parsers + cache
  server/
    schemas.py            # tool output models
    tools.py             # tool specs + error mapping
    mcp_server.py        # MCP transport wiring (stdio)
mock_vtop/server.py       # local mock VTOP server for dev/tests
tests/                    # unit + integration + end-to-end MCP tests
docs/vtop-endpoints.md    # discovered endpoint map (tool → endpoint → parser)
```

## Limitations (faithful to VTOP)

- VTOP's current-credits endpoint does **not** expose a GPA — the CGPA tool
  reports CGPA and credits only.
- The course-details endpoint exposes attendance % + remarks, **not** marks or
  assessment components — `get_marks` reports availability explicitly rather
  than fabricating data.
- The proctor-message endpoint can legitimately return nothing.

## License

MIT
