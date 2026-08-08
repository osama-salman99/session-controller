# session-controller

Resume and stop Claude Code sessions on the VPS from a phone.

**Live at https://session.example.test** (behind the shared `osmosis_sso` login).

<img src="docs/screenshot-mobile.png" width="320" alt="The session list on a phone">

## What it is

A single-file Python HTTP server on the VPS host. It lists every Claude session
that has been `/rename`d, shows which are running and how much context each is
carrying, and gives each row one button: **Resume** or **Stop**.

Resuming a session brings it up already bridged to the Claude app — it shows up
under its own title in Recents on the phone, ready to talk to.

## Why it replaced remote-control-server

The predecessor (`remote-control-server`, still live at
`coder.example.test/session`) drove the Claude TUI through tmux and scraped the
pane: wait for a prompt to render, type `/rc`, watch for a bridge link to appear,
parse it out. Every step was a race against a terminal UI that redraws when it
likes, and losing one meant a session came back renamed, unbridged, or not at
all.

`claude --resume <id> --remote-control [name]` does all of that in a single
call. So the whole scraping layer is gone:

| gone | replaced by |
|---|---|
| tmux session per pane | `docker exec -d` + a pty from `launcher.py` |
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
terminal, so `launcher.py` runs inside the container under `pty.fork()`.
`script -qec` would also supply a pty but copies its own stdin into it, and a
detached launch has no stdin. `CLAUDE_BIN` is resolved per launch from an
**interactive** shell — `bash -lc` answers with the wrong (older) install,
because `~/.bashrc` returns before the `PATH` export for non-interactive shells.

**Guards.** A resume is refused when the container has under 450MB of anon
headroom or the host under 500MB available — on a busy server, launching anyway just produces a confusing timeout.

## Endpoints

| route | what |
|---|---|
| `GET /` | the page |
| `GET /api/sessions` | rows: title, id, live, status, ctx, mtime |
| `POST /api/resume` | `{session_id, title}` |
| `POST /api/stop` | `{session_id}` — SIGTERM, never KILL |
| `GET /healthz`, `/api/version` | build version, no auth |

Auth is the shared `osmosis_sso` cookie; unauthenticated browsers are redirected
to `auth.example.test` with `?next` back here. A direct loopback probe with no
`X-Forwarded-*` headers skips it, so a health check is not answered with a login
redirect.

## Deploy

```bash
./deploy.sh          # rsync to the VPS, restart, verify
```

Layout on the VPS:

| path | what |
|---|---|
| `/opt/session-controller/` | `server.py`, `launcher.py`, `server.log` |
| `/etc/systemd/system/session-controller.service` | the unit (port 8221) |
| `/etc/caddy/Caddyfile` | the `session.example.test` vhost |

TLS is the shared Cloudflare origin certificate, not ACME, so the vhost is valid
before DNS for it exists.

## Not done here

* **Send a message to a running session** and **Restart all** are gone with the
  scraping layer. If they return it will be through a supported interface.
* No auto-deploy yet — this is not in vps-health's `deploy-config.json`.
