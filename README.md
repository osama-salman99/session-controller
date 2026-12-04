# session-controller

Resume and stop Claude Code sessions on the VPS from a phone.

**Live at https://session.example.test** (behind the shared `osmosis_sso` login).

## What it is

A single-file Python HTTP server on the VPS host. It lists every Claude session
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
transcript. One `grep -H` across `~/.claude/projects/-home-coder/*.jsonl` pulls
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
since its last measurable turn reports `compacted` rather than its stale
pre-compaction size.

**Launching.** `claude --resume … --remote-control` refuses to run without a
terminal, so the embedded `LAUNCHER_SRC` runs inside the container under
`pty.fork()`, shipped in base64'd.
`script -qec` would also supply a pty but copies its own stdin into it, and a
detached launch has no stdin. `CLAUDE_BIN` is resolved per launch from an
**interactive** shell — `bash -lc` answers with the wrong (older) install,
because `~/.bashrc` returns before the `PATH` export for non-interactive shells.

**Guards.** With the workspace container memory-capped and a resumed session
costing ~400MB, a resume is refused unless `memory.max - memory.current` leaves
600MB — the figure the kernel actually enforces. Most of what fills that cap is
reclaimable page cache, so a short reading first triggers `memory.reclaim` and a
re-read rather than a flat refusal. Counting only anon here was a real bug: it
reported 2GB free at 181MB from the limit and the kernel OOM-killed three
sessions seconds after they bridged.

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
| `GET /healthz`, `/api/version`, `/version.json` | build version, no auth |
| `GET /favicon.svg`, icons, fonts, `/manifest.json`, `/brand.css` | no auth |

Auth is the shared `osmosis_sso` cookie; unauthenticated browsers are redirected
to `auth.example.test` with `?next` back here. A direct loopback read with no
`X-Forwarded-*` headers skips it, so a health check is not answered with a login
redirect (changing anything always takes the login).

Every route is listed in `ROUTES` in `server.py`, as public or as needing the
`session:control` privilege, and one check before any route enforces it: a
route that is not listed answers 404, and `tests/test_route_table.py` fails if a
path handled in a `do_*` method is missing from the table. The owner (the
`ADMIN_USERNAME` account, v1 cookie) holds every privilege with no network call.
Anyone else signed in (v2 cookie) is looked up at `AUTH_ME_URL` (default
`http://127.0.0.1:8209/api/me`, answers kept 15 s, the last yes reused up to
5 min when it can't be reached); without the privilege they get a "no access"
page with a sign-out button, or `403 {"error":"no access"}` for API calls.

## Deploy

Push to `master`. GitHub Actions publishes `server.py` (plus its `.sha256`) as a
release and Deploy (deploy.example.test) installs it and restarts the unit — the same
path every other service on this VPS uses. The pty launcher is embedded in
`server.py` so there is exactly one artifact to install.

`./deploy.sh` pushes the working copy directly, for when CI is not an option. It
stamps the badge `dev-<sha>*` so a hand-pushed build is never mistaken for a
released one.

Layout on the VPS:

| path | what |
|---|---|
| `/opt/session-controller/` | `server.py`, `server.log` |
| `/etc/systemd/system/session-controller.service` | the unit (port 8221) |
| `/etc/caddy/Caddyfile` | the `session.example.test` vhost |

TLS is the shared Cloudflare origin certificate, not ACME, so the vhost is valid
before DNS for it exists.

## Not done here

* **Send a message to a running session** and **Restart all** are gone with the
  scraping layer. If they return it will be through a supported interface.
