# session-controller

Resume and stop Claude Code sessions on your server from a phone.

It runs at `session.<your domain>`, behind the shared `osmosis_sso` login of
[auth-core](https://github.com/<owner>/auth-core)'s sign-in service.

## What it does

A single-file Python HTTP server on the host, next to a Coder workspace container where the sessions run. It lists every Claude session
that has been `/rename`d, shows which are running and how much context each is
carrying, and gives each row one button: **Resume** or **Stop**. **+ New**
starts a fresh session under a name you pick. Stopping and starting both ask
first.

Resuming a session brings it up already bridged to the Claude app — it shows up
under its own title in Recents on the phone, ready to talk to.

## Why it replaced remote-control-server

The predecessor (`remote-control-server`) drove the Claude TUI through tmux and scraped the
pane: wait for a prompt to render, type `/rc`, watch for a bridge link to appear,
parse it out. Every step was a race against a terminal UI that redraws when it
likes, and losing one meant a session came back renamed, unbridged, or not at
all.

`claude --resume <id> --remote-control [name]` does all of that in a single
call. So the whole scraping layer is gone:

| gone | replaced by |
|---|---|
| tmux session per pane | `docker exec -d` + a pty from `LAUNCHER_SRC` |
| `wait_until_loaded` / `capture` pane polling | the process registry |
| typing `/rc`, `poll_for_link` | `--remote-control` |
| `fork_resume` on a failed reattach | nothing — there is no reattach |
| `type_message`, Restart-all | dropped (both were TUI typing) |

~3300 lines became ~700.

## How it works

**Names → ids.** A renamed session writes a `custom-title` record into its own
transcript. One `grep -H` across the workspace's `~/.claude/projects/<project>/*.jsonl` pulls
just those lines out in a single round trip — that index is the only
name→id mapping there is now that nothing drives the TUI's session picker.

**Liveness.** Two sources, unioned:

* `~/.claude/sessions/<pid>.json` — one file per running session, removed on
  exit, carrying the title, live idle/busy status and the bridge link. A stale
  file (process gone) is ignored, because that is exactly what puts a green dot
  on a dead row.
* process argv — `claude --resume <id>` names its own session, and needs nothing
  the session itself wrote down.

**Context size.** Read off the last assistant turn's usage in each transcript,
tailing only the last 1MB of files whose mtime moved. A session that compacted
since its last measurable turn shows an estimate (`~80k`) rather than its stale
pre-compaction size: what the compaction recorded as kept, plus a fixed 55k for
what every request carries besides. Without that record it says `compacted`.

**Launching.** `claude --resume … --remote-control` refuses to run without a
terminal, so the embedded `LAUNCHER_SRC` runs inside the container under
`pty.fork()`, shipped in base64'd.
`script -qec` would also supply a pty but copies its own stdin into it, and a
detached launch has no stdin. `CLAUDE_BIN` is resolved per launch from an
**interactive** shell — `bash -lc` answers with the wrong (older) install,
because `~/.bashrc` returns before the `PATH` export for non-interactive shells.

**Guards.** With the workspace container memory-capped and a resumed session
costing ~400MB, a resume is refused unless `memory.max - memory.current` leaves
600MB (`MIN_CONTAINER_HEADROOM_MB`) — the figure the kernel actually enforces. Most of what fills that cap is
reclaimable page cache, so a short reading first triggers `memory.reclaim` and a
re-read rather than a flat refusal. Counting only anon here was a real bug: it
reported 2GB free at 181MB from the limit and the kernel OOM-killed three
sessions seconds after they bridged.

**Notifications.** Three days before Claude's sign-in runs out, and again if it has, a notification goes to
the phones that turned them on in the Sessions home-screen app: standard Web Push, encrypted for each phone.
The page offers this once it runs as a home-screen app. While no phone has signed up the alert goes through
Health's local inbox instead (`HEALTH_NOTIFY_URL`), and one that nobody took is tried again ten minutes later.

## Endpoints

| route | what |
|---|---|
| `GET /` | the page |
| `GET /api/sessions` | rows: title, id, live, status, ctx, mtime |
| `GET /api/limits` | the account's usage, fetched from Health and kept 30 s |
| `GET /usage.js` | Health's shared usage rings, read from Health every 10 s; with the page's `?v=` tag kept a year |
| `POST /api/new` | `{title}` — start a fresh session |
| `POST /api/resume` | `{session_id, title}` |
| `POST /api/stop` | `{session_id}` — SIGTERM, never KILL |
| `POST /api/stop-all` | stop every running session (helpers skipped), each as its own Stop would |
| `POST /api/dismiss` | `{key}` — drop a launch record, so the × on an alert sticks |
| `POST /api/signin/start` | start `claude auth login`, answer the link to open |
| `POST /api/signin/code` | `{code}` — hand the pasted code to the waiting sign-in |
| `GET /api/push/key` | the public key a phone signs up for notifications with |
| `POST /api/push/subscribe` | `{endpoint, p256dh, auth}` — send this phone the notifications |
| `GET /healthz`, `/api/version`, `/version.json` | build version, no auth |
| `GET /favicon.svg`, icons, fonts, `/manifest.json`, `/brand.css`, `/sw.js` | no auth |

Auth is the shared `osmosis_sso` cookie; unauthenticated browsers are redirected
to `auth.<your domain>` with `?next` back here. One read skips it: vps-health's
session-name lookup, a `GET /api/sessions` straight at the loopback port with no
`X-Forwarded-*` headers and an `X-Session-Names` header, gets each session's name
and ids only. Everything else, the page and changes included, takes the login.

Every route is listed in `ROUTES` in `server.py`, as public or as needing the
`session:control` privilege, and one check before any route enforces it: a
route that is not listed answers 404, and `tests/test_route_table.py` fails if a
path handled in a `do_*` method is missing from the table.

The service holds no signing key and never checks the cookie itself: it asks the
sign-in service at `AUTH_ME_URL` (default `http://127.0.0.1:8209/api/me`, only the
login cookie sent, 0.5 s to connect, 1.5 s in all) who the cookie belongs to, so a
new key restarts only the sign-in service. Answers are kept 15 s per cookie (by its
hash, at most 1000). While the sign-in service can't be reached the last yes is
reused: the owner's until the cookie runs out, a guest's for 5 minutes. The owner
(the answer's `owner: true`) holds every privilege; a guest holds the answer's
`privileges` and, without the one needed, gets a "no access" page with a sign-out
button, or `403 {"error":"no access"}` for API calls. A cookie that has run out or
an answer naming someone else counts as not signed in.

## Deploy

Push to `master`. GitHub Actions publishes `server.py` (plus its `.sha256`) as a
release; a deployer installs it and restarts the unit. The pty launcher is embedded in
`server.py` so there is exactly one artifact to install.

`./deploy.sh` pushes the working copy directly, for when CI is not an option. It
stamps the badge `dev-<sha>*` so a hand-pushed build is never mistaken for a
released one.

What goes on the server:

| file | what |
|---|---|
| `server.py` | the whole service, in an install folder of your choice (the unit and `deploy.sh` use `/opt/session-controller/`) |
| `systemd/session-controller.service` | the unit (port 8221, run as root for `docker exec`) |
| `caddy-vhost.conf` | the `session.<your domain>` site for the reverse proxy |

TLS is the shared Cloudflare origin certificate, not ACME, so the vhost is valid
before DNS for it exists.

In the workspace, `hooks/pause-for-restart.py` goes in `~/.claude/hooks/`, registered for
PostToolUse and PreToolUse (matcher `*` for both). Before a session is restarted with a larger
context window, it tells the session's helpers to report where they stopped and end (refusing any
further step but writing notes), so the restart kills none of them; the session starts them again afterwards. Without the hook the restart
just waits until the helpers finish.

A session gets the larger window by itself when it compacts three times within an hour, twice within
20 minutes, or once if it did the latter in the last three days (kept in
`~/.claude/state/context-bursts.json`). A working session picks its cut-off step up again with
nothing added to the chat; if it does not start within 90 seconds it gets a short message instead.

## Settings

Environment variables, e.g. in a file the unit loads:

| Setting | What it is |
|---|---|
| `CONTAINER` | The Coder workspace container the sessions run in (required) |
| `BASE_DOMAIN` | Your domain (required): this page is `session.<domain>`, the sign-in `auth.<domain>` |
| `AUTH_ME_URL` | Where the sign-in service answers who a login cookie belongs to (default `http://127.0.0.1:8209/api/me`) |
| `CONTAINER_HOME` | The workspace user's home folder in the container (default `/home/coder`) |
| `MIN_AVAILABLE_MB`, `MIN_CONTAINER_HEADROOM_MB` | Memory that must be free before a launch (default 500 and 600) |
| `CLAIMS_DIR` | Optional board of what each session waits on (shows On hold; default `~/.claude/shared/claims` in the container) |
| `AUTH_URL` | The sign-in page signed-out browsers are sent to (default `https://auth.<domain>/`) |
| `LOG_FILE`, `ALERTS_FILE`, `LIMIT_FILE` | Its log, its alerts and its usage-limit waits (default: files in `/opt/session-controller/`) |
| `PUSH_FILE`, `SIGNIN_ALERT_FILE` | The notification key with the signed-up phones, and which sign-in alerts went out (default: files in `/opt/session-controller/`) |
| `HEALTH_NOTIFY_URL` | Health's local alert inbox (default `http://127.0.0.1:8201/notify`) |
| `COMPACT_LOCK` | A lock file shared with an hourly compaction job, if you run one (default under `~/.claude/shared/` in the container) |
| `HEALTH_PORT_FILE` | Optional: a file holding the port the health page serves on, for the usage strip (default 8200 when absent) |
| `PORT` | Default 8221 |

Every session started here runs with `--dangerously-skip-permissions`: nobody is at its terminal to answer a
permission prompt.

## Running it

You need Python 3 (plus its `cryptography` package for the notifications, `python3-cryptography` on Ubuntu; the rest is
standard library), Docker, and a running workspace container with
Claude Code signed in. On the host:

```bash
git clone https://github.com/<owner>/session-controller
cd session-controller
CONTAINER=<workspace container> BASE_DOMAIN=example.org LOG_FILE=./server.log python3 server.py
```

It listens on `127.0.0.1:8221` only; put a reverse proxy with TLS in front of it. Each test runs on its own,
for example `python3 tests/test_route_table.py`; the release workflow lists the ones it runs.

## Not done here

* **Send a message to a running session** and **Restart all** are gone with the
  scraping layer. If they return it will be through a supported interface.

## Licence

MIT, see LICENSE.
