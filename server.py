#!/usr/bin/env python3
"""session-controller — resume and stop Claude Code sessions from a phone.

Served at https://session.example.test. Runs on the VPS host (not in the
workspace container) and reaches claude through `docker exec`, because the host
is where systemd can supervise it and the container is where the credentials,
the repos and the transcripts live.

WHY THIS EXISTS
---------------
Its predecessor (remote-control-server, /session) drove the Claude TUI by
running it inside tmux and screen-scraping the pane: wait for a prompt to
appear, type `/rc`, watch for a link to be rendered, parse it out. That worked,
but every one of those steps is a race against a TUI that redraws when it feels
like it, and when one lost the race a session came back renamed, unbridged, or
not at all.

`claude --resume <id> --remote-control [name]` does the whole thing in one
call — the session comes up already bridged to the Claude app under its own
title. So the scraping layer is gone entirely: no tmux, no pane capture, no
typing into a composer, no fork-on-failure. What is left is a list, a Resume
button and a Stop button.

WHAT IT DOES NOT DO
-------------------
The old server could also send a message into a running session and restart the
whole fleet. Both were built on typing into the TUI, so both went with it. If
they come back it will be through a supported interface, not a pane scrape.

AUTHENTICATION
--------------
Never shows a login form and never checks a password: it validates the shared
`osmosis_sso` cookie (HMAC, key from the systemd drop-in) and bounces anyone
else to the central login at auth.example.test with ?next back here. A direct
loopback probe with no forwarded headers — the deployer's health check — gets a
plain 200 without any of that.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlparse
import base64
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import threading
import time

# Replaced at release time (CI seds __OSMOSIS_VERSION__ -> v<run>). Served
# uncached at /api/version and baked into the page, so a stale phone tab is
# visible as a mismatch instead of being debugged as a code bug.
VERSION = '__OSMOSIS_VERSION__'

PORT = int(os.environ.get('PORT', '8221'))
CONTAINER = os.environ.get('CONTAINER', '')
PROJECT_DIR = '/home/coder/.claude/projects/-home-coder'
# claude writes one JSON file per running process here, <pid>.json, and removes
# it on exit. It carries the session id, the /rename title, the live idle/busy
# status and the current bridgeSessionId. Contrary to an earlier reading of it,
# `--remote-control` resumes DO register here — verified on a resumed
# session, which wrote a full entry including its bridgeSessionId.
SESSIONS_DIR = '/home/coder/.claude/sessions'
# Where the pty launcher leaves its account of how a launch ended. Inside the
# container, because that is the only filesystem both sides can see.
LAUNCH_LOG_DIR = '/home/coder/.claude/session-controller'
LOG_FILE = os.environ.get('LOG_FILE', '/opt/session-controller/server.log')
# The login form is served from auth's ROOT, not /login: that path exists but
# only accepts the POST the form submits, so sending a browser there returns a
# bare 405 error page instead of a login. Every other service on the fleet
# redirects to the root, and so must this one.
AUTH_URL = os.environ.get('AUTH_URL', 'https://auth.example.test/')
SSO_SIGNING_KEY = os.environ.get('SSO_SIGNING_KEY', '')

# Launching another claude on a server that is already tight produces a slow,
# confusing timeout rather than an error. Refuse early instead. Same numbers the
# old server settled on after watching real launches fail.
MIN_AVAILABLE_MB = 500
# A resumed session settles around 380-400MB RSS and spikes above that while it
# replays the transcript. With the container memory-capped, this is the number that
# decides whether a resume lives or gets OOM-killed — keep it above what a whole
# session costs, not just above the steady state.
MIN_CONTAINER_HEADROOM_MB = 600

# How long a resume gets to show up in the registry before we call it failed.
# A cold resume of a large transcript is slow; 90s is comfortably past the
# worst observed and still short enough to be a useful signal.
LAUNCH_TIMEOUT = 90

# Registering is not the same as staying up. A session that bridges and then
# quits seconds later looks like a success to anything that only waits for it to
# appear — which is how the failure people actually report ("it comes up, then
# it's gone") went unexplained. Keep watching this long after it registers.
SETTLE_TIMEOUT = 75

_LOG_LOCK = threading.Lock()


def log(msg):
    line = f'{time.strftime("%Y-%m-%d %H:%M:%S")} {msg}\n'
    with _LOG_LOCK:
        try:
            with open(LOG_FILE, 'a') as f:
                f.write(line)
        except OSError:
            pass


# ---------------------------------------------------------------- container --

def docker_exec(*args, timeout=20):
    """A timeout here is an expected event, not an error: every call competes
    with whatever claude is booting on a small server. Report it as a failed
    result and let callers — all of which poll — try again."""
    try:
        return subprocess.run(
            ['docker', 'exec', '-u', 'coder', CONTAINER, *args],
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        log(f'docker exec timed out after {timeout}s: {" ".join(args)[:80]}')
        return subprocess.CompletedProcess(args, 1, stdout='', stderr='timeout')
    except OSError as e:
        log(f'docker exec failed: {e!r}')
        return subprocess.CompletedProcess(args, 1, stdout='', stderr=str(e))


# The pty launcher, embedded rather than kept in its own file.
#
# It runs INSIDE the workspace container (shipped in base64'd, see launch()),
# never here, so it was never importable anyway — and keeping it inline makes
# server.py the single deployable artifact, which is what lets the deployer
# install this service the way it installs any single-file service: fetch one
# file, drop it on target, restart the unit. A second file would need a tarball
# and a different deploy kind to stay in sync with the first.
#
# Why a pty at all: `claude --resume … --remote-control` refuses to run without
# a terminal — with no tty it falls through to non-interactive mode and dies
# with "No deferred tool marker found in the resumed session". `script -qec`
# supplies a pty too, but also copies its own stdin into it, and a detached
# launch has no stdin, leaving survival across EOF up to the util-linux version.
# pty.fork() gives the child a controlling terminal without caring about stdin.
#
# argv passes straight through to claude. That matters beyond convenience: the
# running process's argv (`claude --resume <id> …`) is a liveness signal the
# server can read without trusting anything the session wrote down.
LAUNCHER_SRC = r'''
import os
import pty
import sys

try:
    os.setsid()          # own session; nothing upstream can signal-sweep it away
except OSError:
    pass                 # already a session leader — fine

pid, fd = pty.fork()
if pid == 0:
    os.chdir('/home/coder')     # launching from elsewhere trips "workspace not trusted"
    env = dict(os.environ)
    # Non-negotiable: an auto-update swaps the shared claude binary out from
    # under every in-flight session on this VPS and kills them.
    env['DISABLE_AUTOUPDATER'] = '1'
    env.setdefault('TERM', 'xterm-256color')
    # CLAUDE_BIN is not optional in practice — this VPS has two installs and
    # resuming a transcript with the older one is not a thing to leave to PATH
    # order. argv[0] stays the bare name so the process still looks like every
    # other claude in `ps`.
    binary = env.get('CLAUDE_BIN') or 'claude'
    argv = ['claude'] + sys.argv[1:]
    try:
        if os.path.isabs(binary):
            os.execve(binary, argv, env)
        else:
            os.execvpe(binary, argv, env)
    except Exception:
        pass
    os._exit(127)

# Drain the pty. Mostly because a full buffer would block the child mid-render,
# but the last few KB are also the only account of WHY a launch failed: claude
# reports its problems to the terminal and then exits, and with the output
# discarded the server could only ever say "it did not come up".
tail = b''
while True:
    try:
        chunk = os.read(fd, 65536)
    except OSError:
        break
    if not chunk:
        break
    tail = (tail + chunk)[-8000:]

status = 0
try:
    _, status = os.waitpid(pid, 0)
except OSError:
    pass

# Written unconditionally, including on success: a session that comes up and
# then quits an hour later is a different fact from one that never started,
# and the server can tell them apart by whether it registered in between.
path = os.environ.get('LAUNCH_LOG')
if path:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as f:
            f.write(('exit %d\n' % status).encode())
            f.write(tail)
    except OSError:
        pass
'''


def claude_binary():
    """Absolute path to the claude a real session would run.

    This VPS has two installs and they are not the same version: /usr/bin/claude
    is what a bare `docker exec` PATH resolves, ~/.npm-global/bin/claude (first
    on the interactive PATH) is what every human-started session actually uses.
    Resuming a transcript with the older binary is not something to leave to
    PATH order, so ask the shell — and ask it INTERACTIVELY. `bash -lc` is the
    obvious choice and the wrong one: ~/.bashrc returns immediately for a
    non-interactive shell, several lines before the export that puts
    ~/.npm-global/bin on PATH, so a login shell answers /usr/bin/claude while
    every real session runs the other one. `-i` is what makes that export run.

    Resolved per launch rather than cached: an npm update moves it, and a launch
    is rare enough that one extra exec costs nothing.
    """
    r = docker_exec('bash', '-ic', 'command -v claude', timeout=15)
    path = r.stdout.strip().splitlines()[-1] if r.returncode == 0 and r.stdout.strip() else ''
    if not path.startswith('/'):
        log('claude_binary: could not resolve claude; falling back to PATH order')
        return 'claude'
    return path


def fleet_pin():
    """The fleet's `model` and `effortLevel` from ~/.claude/settings.json.

    Every launch passes these explicitly. Without them a switch of the fleet
    model never reaches an existing session: `claude --resume` restores the
    model and effort the session was LAST on, and settings.json only seeds
    brand-new sessions — so Restart all brought every session back on the old
    model. Read per launch so a switch applies to the very next one. Either
    value missing just means that flag is left off.
    """
    r = docker_exec('cat', '/home/coder/.claude/settings.json', timeout=15)
    try:
        d = json.loads(r.stdout) if r.returncode == 0 else {}
    except ValueError:
        log('fleet_pin: settings.json is not valid JSON; launching without a pin')
        d = {}
    model, effort = d.get('model'), d.get('effortLevel')
    return (model if isinstance(model, str) and model else None,
            effort if isinstance(effort, str) and effort else None)


def launch_key(session_id, title):
    """Filename the launcher writes its record to.

    A resume has an id; a new session does not yet have one — it invents its
    own — so it is tracked by title, the same way _watch_new does. Slugged
    rather than quoted because this becomes a path.
    """
    if session_id:
        return session_id
    return 'new-' + re.sub(r'[^A-Za-z0-9_-]', '_', title)[:60]


def launch(session_id, title, fork=False):
    """Start `claude --resume <session_id> --remote-control <title>`, detached.

    `docker exec -d` returns immediately and leaves the process parented to the
    container runtime, so it outlives this request and this server. The pty that
    claude insists on comes from LAUNCHER_SRC, shipped in as base64 so no part
    of it has to survive a trip through two layers of shell quoting.
    """
    payload = base64.b64encode(LAUNCHER_SRC.encode()).decode()
    # The record has to be removed first, or the watcher reads the PREVIOUS
    # attempt's exit and reports a failure that already happened.
    key = launch_key(session_id, title)
    log_path = f'{LAUNCH_LOG_DIR}/{key}.log'
    # claude's own debug log, pinned to a path this server chooses rather than
    # the default ~/.claude/debug/<id>.txt. It is the only place the real reason
    # for a launch failure is written — the pty shows a session that came up and
    # then a normal exit banner, while this file says "Epoch mismatch (409)".
    # --debug-file writes to the file only; it does not put debug output on the
    # screen, so a session launched this way looks no different to sit in.
    dbg_path = f'{LAUNCH_LOG_DIR}/{key}.debug'
    docker_exec('rm', '-f', log_path, dbg_path, timeout=15)
    args = [
        'docker', 'exec', '-d', '-u', 'coder',
        '-e', 'HOME=/home/coder',
        '-e', 'DISABLE_AUTOUPDATER=1',
        '-e', f'LAUNCH_LOG={log_path}',
        '-e', f'CLAUDE_BIN={claude_binary()}',
        CONTAINER,
        'python3', '-c', f'import base64;exec(base64.b64decode("{payload}"))',
        '--debug-file', dbg_path,
        # --dangerously-skip-permissions: every session started here runs without
        # permission prompts. Without it a prompt blocks the session behind a TUI
        # dialog nobody is looking at. Only start sessions here you would trust so.
        '--dangerously-skip-permissions',
    ]
    if session_id:
        args += ['--resume', session_id]
        # Replays the same conversation under a NEW id, onto a bridge nobody
        # else is holding. The original transcript is not touched — it stays on
        # disk exactly as it was, and the copy is what carries on.
        if fork:
            args += ['--fork-session']
    # --name and --remote-control are NOT interchangeable: --remote-control
    # names the BRIDGE, while --name sets the session's own display name — the
    # one that lands in the registry and the transcript, and so the only one
    # this server (or the picker, or the user) can find it by afterwards.
    #
    # Both paths need it. A new session started with only --remote-control came
    # up live and bridged as `workspace-1`, never matching the name that had just
    # been typed. A *resume* is the same story and was the more confusing half:
    # the session came back correctly, bridged and idle, but registered as
    # `workspace-2` — so from the outside "Health" looked like it had failed to
    # resume when in fact it was running under a name nobody recognised.
    model, effort = fleet_pin()
    if model:
        args += ['--model', model]
    if effort:
        args += ['--effort', effort]
    if title:
        args += ['--name', title]
    # --remote-control's name argument is optional; with no title, leaving it
    # off lets claude pick its own rather than inventing a placeholder.
    args += ['--remote-control'] + ([title] if title else [])
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError) as e:
        return f'launch failed: {e!r}'
    if r.returncode != 0:
        return (r.stderr or r.stdout or 'docker exec failed').strip()[:300]
    return None


# ------------------------------------------------------------------ memory --

def available_mem_mb():
    """Host MemAvailable, in MB."""
    try:
        with open('/proc/meminfo') as f:
            for line in f:
                if line.startswith('MemAvailable:'):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


def container_scope():
    """cgroup path of the workspace container, or None.

    Resolved fresh every time: the container is recreated whenever the Coder
    workspace restarts and its id — and so this path — changes with it. A
    hard-coded path goes stale silently and the guard below then falls open.
    """
    try:
        r = subprocess.run(['docker', 'inspect', '-f', '{{.Id}}', CONTAINER],
                           capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return None
        path = f'/sys/fs/cgroup/system.slice/docker-{r.stdout.strip()}.scope'
        return path if os.path.isdir(path) else None
    except Exception:
        return None


def _memory_stat(scope):
    st = {}
    try:
        with open(f'{scope}/memory.stat') as f:
            for line in f:
                k, _, v = line.partition(' ')
                try:
                    st[k] = int(v)
                except ValueError:
                    pass
    except OSError:
        pass
    return st


def container_headroom_mb(droppable=False):
    """Room for another claude inside the container, in MB. None if uncapped.

    The gate uses the strict figure (max - current) because that is the only
    one the kernel enforces, and the arithmetic that counted anon+slab instead
    is exactly what reported 2GB free while sessions were being OOM-killed.

    `droppable=True` adds back the page cache the kernel can drop without
    anyone noticing — inactive file pages and reclaimable slab. That is for
    display only: the strict number swings by tens of MB between two page
    loads as cache comes and goes, which reads as a broken gauge rather than
    as "this gets reclaimed the moment something asks for it". Active file
    cache is deliberately NOT counted; treating warm cache as free is the same
    optimism that caused the kills.
    """
    scope = container_scope()
    if not scope:
        return None
    try:
        with open(f'{scope}/memory.max') as f:
            limit = f.read().strip()
        if limit == 'max':
            return None
        with open(f'{scope}/memory.current') as f:
            current = int(f.read().strip())
        free = int(limit) - current
        if droppable:
            st = _memory_stat(scope)
            free += st.get('inactive_file', 0) + st.get('slab_reclaimable', 0)
        return free // (1024 * 1024)
    except Exception as e:
        # A read failure is NOT "no limit", but returning None still falls
        # through to the host check rather than rejecting every launch on a
        # transient cgroup hiccup. Log it — a persistent failure would otherwise
        # disable this guard in silence.
        log(f'container_headroom_mb: cgroup read failed ({e!r}); using the host check')
        return None


def reclaim_container(mb):
    """Ask the kernel to hand back `mb` of the container's page cache.

    The cgroup fills its cache up to the limit as a matter of course, so a
    reading below the threshold usually means "mostly cache", not "genuinely
    full". memory.reclaim converts that guess into a fact before we launch:
    afterwards the headroom number either really is there or really isn't.

    Best-effort by design — a short write returns EAGAIN, which just means the
    kernel freed less than asked. The caller re-reads either way.
    """
    scope = container_scope()
    if not scope:
        return
    try:
        with open(f'{scope}/memory.reclaim', 'w') as f:
            f.write(f'{int(mb) * 1024 * 1024}')
    except OSError as e:
        log(f'reclaim_container: {mb}MB requested, kernel said {e!r}')


def memory_gate():
    """None if there is room to launch, else the reason there isn't."""
    headroom = container_headroom_mb()
    if headroom is not None and headroom < MIN_CONTAINER_HEADROOM_MB:
        want = MIN_CONTAINER_HEADROOM_MB - headroom
        reclaim_container(want + 128)          # a margin, so we clear the bar
        after = container_headroom_mb()
        log(f'memory_gate: {headroom}MB headroom, reclaimed for {want}MB more '
            f'-> {after}MB')
        headroom = after if after is not None else headroom
    if headroom is not None and headroom < MIN_CONTAINER_HEADROOM_MB:
        return (f'Only {headroom}MB free inside the workspace container '
                f'(need {MIN_CONTAINER_HEADROOM_MB}MB). Stop a session first.')
    avail = available_mem_mb()
    if avail is not None and avail < MIN_AVAILABLE_MB:
        return (f'Only {avail}MB available on the VPS '
                f'(need {MIN_AVAILABLE_MB}MB). Stop a session first.')
    return None


# ----------------------------------------------------------------- liveness --

SESSION_ID_RE = re.compile(r'^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$', re.I)
_RESUME_ARGV_RE = re.compile(r'--resume\s+([0-9a-f-]{36})', re.I)


def live_sessions():
    """session_id -> {pid, name, status, bridged} for everything running now.

    Two sources, unioned, because neither alone is complete:

    * the registry (~/.claude/sessions/<pid>.json), which is rich — title, live
      idle/busy status, bridge link — but is written by the session itself, so a
      session that is wedged before it gets that far is invisible in it;
    * process argv, which is authoritative about existence and carries the
      session id whenever the process was started with --resume, but says
      nothing about a session started any other way.

    A registry entry is only believed if its pid is actually running: the file
    is removed on clean exit, so a leftover means the process was killed, and
    that stale entry is exactly what puts a green dot on a dead row.
    """
    script = (
        'echo ===REG; '
        f'for f in {SESSIONS_DIR}/*.json; do [ -f "$f" ] || continue; '
        'echo "--$f"; cat "$f" 2>/dev/null; echo; done; '
        'echo ===PROC; '
        'for d in /proc/[0-9]*; do [ -r "$d/cmdline" ] || continue; '
        'printf "%s " "${d#/proc/}"; '
        # field 2 of statm is resident pages; 4KB each. Cheap, and it is the
        # number that decides what is worth stopping when the container is full.
        'printf "%s " "$(cut -d" " -f2 "$d/statm" 2>/dev/null)"; '
        'tr "\\0" " " < "$d/cmdline" 2>/dev/null; '
        'echo; done'
    )
    r = docker_exec('sh', '-c', script, timeout=25)
    if r.returncode != 0:
        return {}

    section = None
    reg_raw = []      # (pid, parsed json)
    procs = {}        # pid -> argv string
    cur_file, buf = None, []

    def flush():
        if cur_file is None:
            return
        try:
            obj = json.loads(''.join(buf))
        except ValueError:
            return
        base = os.path.basename(cur_file)
        try:
            reg_raw.append((int(base[:-5]), obj))
        except ValueError:
            pass

    for line in r.stdout.splitlines():
        if line == '===REG':
            section = 'reg'
            continue
        if line == '===PROC':
            flush()
            cur_file, buf = None, []
            section = 'proc'
            continue
        if section == 'reg':
            if line.startswith('--'):
                flush()
                cur_file, buf = line[2:], []
            elif cur_file is not None:
                buf.append(line)
        elif section == 'proc':
            pid_str, _, rest = line.partition(' ')
            pages, _, argv = rest.partition(' ')
            # Only real claude processes. Matching "claude" anywhere in argv
            # instead would match the shell running this very scan — the argv
            # self-match trap, which has cost time here more than once.
            if os.path.basename(argv.split(' ', 1)[0]) != 'claude':
                continue
            try:
                procs[int(pid_str)] = (argv, int(pages) * 4 // 1024)
            except ValueError:
                pass

    out = {}
    for pid, obj in reg_raw:
        session_id = obj.get('sessionId')
        if not session_id or pid not in procs:
            continue          # stale file from a killed process
        out[session_id] = {
            'pid': pid,
            'name': obj.get('name') or '',
            'status': obj.get('status') or '',
            'bridged': bool(obj.get('bridgeSessionId')),
            # When the process started, which is the only thing about a live
            # session that does NOT change while it runs — so it is what the
            # list is ordered by. See the sort in sessions().
            'started': obj.get('startedAt') or 0,
            'rss_mb': procs[pid][1],
            # `sdk-cli` is not a session anyone is sitting in: it is a headless
            # `claude -p` a hook started (the precompact distiller, mostly).
            # They register like real sessions, cost ~300MB each, and vanish on
            # their own — so they need to be labelled rather than mistaken for
            # a session worth keeping when the container is full.
            'helper': obj.get('entrypoint') == 'sdk-cli',
        }
    for pid, (argv, rss_mb) in procs.items():
        # A forked resume is running under a NEW id; the one in its argv belongs
        # to the conversation it copied and is not live at all. Trusting argv
        # here put a second, phantom row in the list under the old id — carrying
        # the copy's pid, so Stop on the ghost would have killed the real
        # session. The copy registers under its own id a moment later, which is
        # the only id that is true of it.
        if '--fork-session' in argv.split():
            continue
        m = _RESUME_ARGV_RE.search(argv)
        if not m:
            continue
        session_id = m.group(1)
        if session_id in out:
            continue          # registry already described it, and better
        out[session_id] = {'pid': pid, 'name': '', 'status': '',
                           'bridged': False, 'started': 0,
                           'rss_mb': rss_mb, 'helper': False}
    return out


def stop(session_id):
    """SIGTERM the process running `session_id`. Returns (ok, message).

    TERM, never KILL: claude flushes its transcript and removes its registry
    file on the way out, and a KILL leaves both behind — a truncated history and
    a stale entry that then shows as a live session that cannot be stopped.
    """
    entry = live_sessions().get(session_id)
    if not entry:
        return False, 'That session is not running.'
    # Marked before the kill, not after it: the settle watcher polls every few
    # seconds, and between the TERM landing and this line it would be able to
    # see the session gone without knowing why it went.
    name = entry.get('name') or ''
    mark_stopped(session_id, name)
    r = docker_exec('kill', '-TERM', str(entry['pid']), timeout=15)
    if r.returncode != 0:
        forget_stopped(session_id, name)
        return False, (r.stderr or 'kill failed').strip()[:200]
    log(f'stopped {session_id} (pid {entry["pid"]})')
    return True, 'Stopping…'


def stop_all():
    """Stop every running session, each exactly the way its own Stop would.

    One at a time through stop(), not one bulk kill, so every session gets its
    stop intent marked and its TERM — a session stopped here must not be
    reported afterwards as having gone down on its own.
    """
    ids = list(live_sessions())
    if not ids:
        return False, 'Nothing is running.'
    failed = []
    for session_id in ids:
        ok, message = stop(session_id)
        # Gone between the listing and the kill is what Stop all wanted anyway.
        if not ok and message != 'That session is not running.':
            failed.append(message)
    log(f'stop all: {len(ids)} session(s), {len(failed)} failed')
    if failed:
        return False, (f'Stopped {len(ids) - len(failed)} of {len(ids)}; '
                       f'the rest refused: {failed[0]}')
    return True, f'Stopping {len(ids)} session{"s" if len(ids) != 1 else ""}…'


# ------------------------------------------------------------- transcripts --

def jsonl_mtimes():
    """transcript path -> mtime, for every session on disk."""
    r = docker_exec(
        'sh', '-c',
        f"find {PROJECT_DIR} -maxdepth 1 -name '*.jsonl' -printf '%T@ %p\\n'",
    )
    mtimes = {}
    for line in r.stdout.splitlines():
        if not line.strip():
            continue
        mtime_str, _, path = line.partition(' ')
        try:
            mtimes[path] = float(mtime_str)
        except ValueError:
            pass
    return mtimes


_CTX_CACHE = {}          # transcript path -> (mtime, tokens)
CTX_TAIL_BYTES = 1_000_000
CTX_BATCH = 40           # files per shell invocation; see the argv cap below
CTX_KEYS = ('input_tokens', 'cache_read_input_tokens',
            'cache_creation_input_tokens', 'output_tokens')
# The structural flag on a compaction record, NOT the summary's opening prose.
# Matching the prose misreads any session that merely *discusses* compaction.
COMPACT_RECORD = '"isCompactSummary":true'
CTX_COMPACTED = -1       # compacted since its last measurable turn
CTX_WARN = 200_000       # the point past which compacting pays for itself


def context_tokens(mtimes):
    """session_id -> tokens of context it is carrying.

    Read off the LAST assistant turn's usage: prompt tokens (fresh + cached)
    plus its own output is what the next turn has to carry, which is the number
    that decides whether compacting is worth it.

    Only the tail of each transcript is read, and only for files whose mtime
    moved since last time — these run to tens of MB and the page polls. In the
    steady state that is one file, not forty.
    """
    stale = [p for p, mt in mtimes.items() if _CTX_CACHE.get(p, (None,))[0] != mt]
    if stale:
        keys = '|'.join(CTX_KEYS)
        # A compaction writes its summary but NO new usage record, so the last
        # usage line still reports the pre-compaction size. Reporting that shows
        # a freshly-compacted session as untouched — exactly when someone is
        # looking at it. If the summary is newer than the last usage, say
        # COMPACTED and let the next real turn supply a number.
        # ...and an all-zero usage block is not a measurement either. claude
        # writes a placeholder assistant record for an interrupted turn or an
        # API error — model "<synthetic>", every counter 0. It matches
        # /"usage"/ like a real turn, so taking the last match reported a
        # session as carrying 0 tokens. Worse, it sticks: nothing later
        # overwrites it, so the row reads 0 forever. Measured, one
        # session showed 0 against a real 800,000. Require a non-zero digit
        # somewhere in the block, so only a turn that actually cost tokens
        # counts as the latest measurement.
        awk = (f'/"type":"assistant"/ && /"usage"/ && /"({keys})":[1-9]/ '
               '{ u=$0; un=NR } '
               f'/{COMPACT_RECORD}/ {{ sn=NR }} '
               'END { if (sn > un) { print "COMPACTED"; exit } '
               f'while (match(u, /"({keys})":[0-9]+/)) '
               '{ print substr(u, RSTART, RLENGTH); u = substr(u, RSTART+RLENGTH) } }')
        # Batched: one command per file, and Linux caps a single argv entry at
        # 128KB — a few hundred transcripts is enough to blow it, and the call
        # then dies with "Argument list too long" rather than degrading.
        out = []
        for i in range(0, len(stale), CTX_BATCH):
            script = '; '.join(
                f'echo "@@{p}"; tail -c {CTX_TAIL_BYTES} "{p}" 2>/dev/null | awk \'{awk}\''
                for p in stale[i:i + CTX_BATCH]
            )
            out.append(docker_exec('sh', '-c', script, timeout=60).stdout)
        found = {}       # path -> {token key: count}, or None once compacted
        cur = None
        for line in ''.join(out).splitlines():
            if line.startswith('@@'):
                cur = line[2:]
                found.setdefault(cur, {})
            elif cur is None or found.get(cur) is None:
                continue
            elif line == 'COMPACTED':
                found[cur] = None
            elif ':' in line:
                key, _, val = line.rpartition(':')
                key = key.strip('"')
                # An assistant line carries its usage object TWICE. Summing
                # every match double-counts the whole context, so first wins.
                if key in found[cur]:
                    continue
                try:
                    found[cur][key] = int(val)
                except ValueError:
                    pass
        for p in stale:
            got = found.get(p, {})
            _CTX_CACHE[p] = (mtimes[p],
                             CTX_COMPACTED if got is None else sum(got.values()))
    for p in [p for p in _CTX_CACHE if p not in mtimes]:   # transcript went away
        del _CTX_CACHE[p]
    return {os.path.basename(p)[:-6]: tok for p, (_, tok) in _CTX_CACHE.items()}


_LIST_CACHE = {'at': 0.0, 'value': None}
_LIST_LOCK = threading.Lock()
LIST_TTL = 2.0          # comfortably under the page's 5s poll


def list_sessions_cached():
    """list_sessions() with a short TTL, computed once per burst.

    Every call costs several `docker exec`s, and there is more than one caller
    per tick: an open page polls every 5s, a phone and a laptop both count, and
    each in-flight launch polls too. Serialising them behind one lock also stops
    a slow scan from being started three times over while the first is still
    running, which is what fills the accept queue.
    """
    with _LIST_LOCK:
        now = time.time()
        if _LIST_CACHE['value'] is None or now - _LIST_CACHE['at'] > LIST_TTL:
            _LIST_CACHE['value'] = list_sessions()
            _LIST_CACHE['at'] = time.time()
        return _LIST_CACHE['value']


def list_sessions(limit=30):
    """Every session that has been /rename'd, newest first, plus anything
    running that never was.

    The titles come from the `custom-title` record each renamed session writes
    into its own transcript — which is also the only name->id index there is,
    now that nothing drives the TUI's own session picker. One `grep -H` pulls
    just those lines out of every transcript in a single round trip; the file
    bodies (tens of MB each) never leave the container.
    """
    r = docker_exec(
        'sh', '-c',
        f"grep -H '\"type\":\"custom-title\"' {PROJECT_DIR}/*.jsonl 2>/dev/null",
        timeout=60,
    )
    mtimes = jsonl_mtimes()
    live = live_sessions()

    # Dedupe by session id, keyed to the newest file carrying it: the last
    # custom-title line wins within a file (a session can be renamed more than
    # once), and the newest file wins across duplicates — a stray copy of a
    # transcript shares the same sessionId and would show as a phantom row.
    titles = {}      # session_id -> (title, path)
    best_mtime = {}  # session_id -> mtime of the file the title came from
    for row in r.stdout.splitlines():
        path, sep, line = row.partition(':')
        if not sep or '"type":"custom-title"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        title, session_id = obj.get('customTitle'), obj.get('sessionId')
        if not title or not session_id:
            continue
        mt = mtimes.get(path, 0)
        if session_id not in best_mtime or mt >= best_mtime[session_id]:
            best_mtime[session_id] = mt
            titles[session_id] = (title, path)

    out = []
    for session_id, (title, path) in titles.items():
        entry = live.get(session_id)
        # A rename from inside a session updates the registry but does not write
        # a new customTitle to the transcript, so the transcript title goes stale
        # the moment anyone renames. For something that is running, the registry
        # is the live answer and wins; for a dead one the transcript is all there
        # is. Showing the old name made a session look like a leftover of one the
        # user thought they had closed.
        out.append({
            'title': (entry or {}).get('name') or title,
            'session_id': session_id,
            'mtime': mtimes.get(path, 0),
            'live': entry is not None,
            'status': (entry or {}).get('status', ''),
            'bridged': (entry or {}).get('bridged', False),
            'started': (entry or {}).get('started', 0),
            'rss_mb': (entry or {}).get('rss_mb', 0),
            'helper': (entry or {}).get('helper', False),
        })

    # Anything running that was never renamed — throwaway spawns and the
    # headless helpers the hooks start. They are the bulk of what fills the
    # container, so they have to be visible to be stoppable.
    named = {s['session_id'] for s in out}
    for session_id, entry in live.items():
        if session_id in named:
            continue
        out.append({
            'title': entry.get('name') or session_id[:8],
            'session_id': session_id,
            'mtime': mtimes.get(f'{PROJECT_DIR}/{session_id}.jsonl', 0),
            'live': True,
            'status': entry.get('status', ''),
            'bridged': entry.get('bridged', False),
            'started': entry.get('started', 0),
            'rss_mb': entry.get('rss_mb', 0),
            'helper': entry.get('helper', False),
        })

    # Dedupe by title, so recurring sessions that fresh-launch under the same
    # name don't stack up dead rows. Every LIVE session is always kept — you
    # must be able to see and stop a running one; among the DEAD only the newest
    # per title survives, and a dead one is dropped entirely when a live session
    # already carries that title.
    # Starting is decided BEFORE the dedupe and the sort, because it changes
    # both: a session being resumed has to survive to the top of the list, and
    # it is still a dead row at this point (its process has not registered yet),
    # so anything that drops dead rows could drop the very row the user is
    # waiting on. Cheap enough to do for every candidate — it is a dict lookup.
    for s in out:
        s['starting'] = starting(s['session_id'])

    # Dedupe by title, so recurring sessions that fresh-launch under the same
    # name don't stack up dead rows. Every LIVE session is always kept — you
    # must be able to see and stop a running one; among the DEAD only the newest
    # per title survives, and a dead one is dropped entirely when a live session
    # already carries that title. A row that is starting is exempt: when two
    # dead sessions share a title and you resume the older one, deduping by
    # title would delete the one you just pressed.
    live_titles = {s['title'] for s in out if s['live']}
    newest_dead = {}
    for s in out:
        if s['live'] or s['starting'] or s['title'] in live_titles:
            continue
        cur = newest_dead.get(s['title'])
        if cur is None or s['mtime'] > cur['mtime']:
            newest_dead[s['title']] = s
    out = ([s for s in out if s['live'] or s['starting']]
           + list(newest_dead.values()))
    # Order: whatever is starting, then live, then dead.
    #
    # A session you just pressed Resume on goes straight to the top and stays
    # there — while it is starting because it sorts first, and once it is up
    # because live rows are newest-started first, and it is the newest. Waiting
    # for it is the reason the page is open, so it should not be somewhere down
    # the list behind sessions that have been running for hours.
    #
    # Within each group the key never changes value: start time is fixed for
    # the life of a process and a dead row's mtime has stopped moving. That
    # matters more than it sounds — ordering live rows by transcript mtime
    # (the obvious choice) reshuffled the list under the pointer every few
    # seconds, because a running session rewrites its transcript constantly,
    # and a click could land on whichever row had just slid into place.
    out.sort(key=lambda s: (not s['starting'], not s['live'],
                            -(s['started'] if s['live'] else s['mtime']),
                            s['session_id']))
    out = out[:limit]

    # Context LAST, and only for the rows that survived: there are hundreds of
    # transcripts here but only ~30 rows, and each read tails a multi-MB file.
    ctx = context_tokens({
        f'{PROJECT_DIR}/{s["session_id"]}.jsonl':
            mtimes.get(f'{PROJECT_DIR}/{s["session_id"]}.jsonl', 0)
        for s in out
    })
    for s in out:
        s['ctx'] = ctx.get(s['session_id'], 0)
        s['error'] = launch_error(s['session_id'])
    return out


# ------------------------------------------------------------------ resume --

_LAUNCHES = {}           # launch key -> {'started': ts, 'error': str|None}
_LAUNCH_TITLES = {}      # launch key -> the name to show in an alert
_LAUNCH_LOCK = threading.Lock()

# What someone has just pressed Stop on, keyed by id and by name, holding the
# time of the press. _watch_settle cannot otherwise tell a deliberate stop from
# a session that came up and then died, and it read every stop as the second:
# stopping a session within the settle window was recorded as a failure — and
# where the session's own debug log held a 409 from ordinary bridge churn, that
# "failure" matched the one case with an automatic remedy, so the session was
# forked and came straight back. Stopping a session you had just resumed made it
# reappear every time.
_STOPPED = {}


def mark_stopped(session_id, name):
    """Remember that this session is going away because someone asked it to.

    Recorded under the name as well as the id: a forked copy is watched by name,
    since its id is not the one the fork was started from.
    """
    now = time.time()
    with _LAUNCH_LOCK:
        for k in (session_id, name):
            if k:
                _STOPPED[k] = now
        for k, t in list(_STOPPED.items()):
            if now - t > SETTLE_TIMEOUT * 2:
                del _STOPPED[k]


def stopped_on_purpose(*keys):
    """Whether any of these names something Stop was pressed on recently.

    Bounded by the same window the watcher runs for: past it there is no watcher
    left to mislead, and a session that dies later died of something else.
    """
    now = time.time()
    with _LAUNCH_LOCK:
        return any(k and now - _STOPPED.get(k, 0) <= SETTLE_TIMEOUT
                   for k in keys)


def forget_stopped(*keys):
    """Drop the marks, so the next failure of the same session is still reported."""
    with _LAUNCH_LOCK:
        for k in keys:
            _STOPPED.pop(k, None)


# Alerts outlive this process on purpose. They are dismissed by hand, which
# means they are meant to survive until someone has read them — and this server
# redeploys on every push, so keeping them in memory alone quietly threw away
# the explanation for a failure that happened a minute earlier. Twice.
ALERTS_FILE = os.environ.get('ALERTS_FILE', '/opt/session-controller/alerts.json')


def _save_alerts():
    """Persist the alerting records. Call with _LAUNCH_LOCK held."""
    keep = {k: {'error': r['error'], 'title': _LAUNCH_TITLES.get(k, '')}
            for k, r in _LAUNCHES.items() if r.get('error')}
    try:
        tmp = ALERTS_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(keep, f)
        os.replace(tmp, ALERTS_FILE)
    except OSError as e:
        log(f'could not save alerts: {e!r}')


def _load_alerts():
    """Restore alerts left showing by the previous process."""
    try:
        with open(ALERTS_FILE) as f:
            saved = json.load(f)
    except (OSError, ValueError):
        return
    with _LAUNCH_LOCK:
        for key, rec in saved.items():
            if key in _LAUNCHES or not rec.get('error'):
                continue
            _LAUNCHES[key] = {'started': 0, 'error': rec['error']}
            _LAUNCH_TITLES[key] = rec.get('title') or key[:8]
    if saved:
        log(f'restored {len(saved)} alert(s) from the previous process')


def starting(session_id):
    """Whether a resume for this session is still in flight."""
    with _LAUNCH_LOCK:
        rec = _LAUNCHES.get(session_id)
        return bool(rec and rec['error'] is None)


def alerts():
    """Every launch that ended badly and has not been dismissed.

    Surfaced separately from the rows because a failed NEW session has no row
    to hang off — it never registered, so there is nothing in the transcript
    list or the registry to attach the message to. Keying alerts by the launch
    key covers both kinds with one shape.
    """
    with _LAUNCH_LOCK:
        return [{'key': key,
                 'title': key[4:] if key.startswith('new:') else
                          (_LAUNCH_TITLES.get(key) or key[:8]),
                 'message': rec['error']}
                for key, rec in _LAUNCHES.items() if rec.get('error')]


def dismiss(key):
    """Drop a launch record, which is what makes the × on an alert stick.

    Logged because this is the only thing that removes an alert: when one is
    missing, the log has to be able to say whether it was pressed away or was
    never recorded, and guessing between those two wastes a whole round trip.
    """
    with _LAUNCH_LOCK:
        existed = _LAUNCHES.pop(key, None) is not None
        _LAUNCH_TITLES.pop(key, None)
        _save_alerts()
    log(f'dismissed {key} ({"was showing" if existed else "already gone"})')
    return existed, 'Dismissed.' if existed else 'Already gone.'


def launch_error(session_id):
    """Why the last resume of this session failed, if it did.

    Kept after the fact rather than only toasted at the moment of failure: a
    resume takes up to LAUNCH_TIMEOUT to be declared dead, by which time the
    phone that started it has usually been put down.
    """
    with _LAUNCH_LOCK:
        rec = _LAUNCHES.get(session_id)
        return rec['error'] if rec else None


_ANSI_RE = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[()][A-Z0-9]|\x1b[78=><]')


def _launch_log(key):
    """(exit_status, cleaned tail) from the launcher's record, or None."""
    r = docker_exec('cat', f'{LAUNCH_LOG_DIR}/{key}.log', timeout=15)
    if r.returncode != 0 or not r.stdout:
        return None
    head, _, rest = r.stdout.partition('\n')
    if not head.startswith('exit '):
        return None
    try:
        status = int(head[5:])
    except ValueError:
        return None
    text = _ANSI_RE.sub('', rest).replace('\r', '\n')
    return status, text


# What claude's debug log says, and the one-clause version of it. Ordered:
# the first match wins, so put the specific causes above the general ones.
# A session id is bound to one cloud bridge for good, and whoever attaches to
# it last wins. A resume that loses that race is evicted with a 409 and exits
# through the ordinary goodbye banner, which is why it reads as "it just closed
# itself". This is the failure with a known remedy — see _recover().
BRIDGE_CONFLICT = 'bridge was held by another client — reopened as a copy'

_DEBUG_REASONS = [
    ('epoch mismatch (409', BRIDGE_CONFLICT),
    ('epoch_conflict', BRIDGE_CONFLICT),
    ('oauth token has expired', 'login expired — re-authenticate'),
    ('invalid api key', 'credentials rejected'),
]


def _debug_reason(key):
    """The reason from claude's own debug log, which is where it actually is.

    A contested bridge is the case that makes this necessary: on screen the
    session comes up, prints that remote control is active, and exits through
    the ordinary banner, so the pty tail describes a clean shutdown and nothing
    else. Only the debug log names the 409.
    """
    r = docker_exec('tail', '-n', '400', f'{LAUNCH_LOG_DIR}/{key}.debug',
                    timeout=15)
    if r.returncode != 0 or not r.stdout:
        return None
    low = r.stdout.lower()
    for needle, clause in _DEBUG_REASONS:
        if needle in low:
            return clause
    return None


def _why_it_stopped(key):
    """A short clause naming the reason, from what claude printed on its way out.

    Everything here is a guess dressed as a guess: the CLI has no machine
    readable exit reason, so this matches the handful of messages that have
    actually been seen and otherwise quotes the last line rather than inventing
    an explanation. Kept to one clause on purpose — this lands in a corner of
    the page, and a paragraph there is a paragraph nobody reads.
    """
    got = _launch_log(key)
    if not got:
        return None
    status, text = got
    low = text.lower()

    # The debug log outranks the screen: a session killed by the bridge still
    # prints a tidy exit banner, so trusting the pty would call that "exited on
    # its own" and send someone looking in the wrong place entirely.
    known = _debug_reason(key)
    if known:
        return known

    if status and status != 0:
        signal = status & 0x7f
        if signal == 9:
            return 'out of memory — stop a session and retry'
        if signal:
            return f'killed by signal {signal}'

    if 'no deferred tool marker' in low:
        return 'needs a terminal to resume (launcher bug)'
    if 'no conversation found' in low:
        return 'no such conversation to resume'
    if 'usage limit' in low or 'rate limit' in low:
        return 'usage limit reached'

    lines = [l.strip() for l in text.split('\n') if l.strip()]
    if any('resume this session with' in l.lower() for l in lines):
        return 'came up, then exited on its own'
    last = next((l for l in reversed(lines) if len(l) > 3), '')
    if not last:
        return None
    return last[:90] + ('…' if len(last) > 90 else '')


_RECOVERED = {}     # session_id -> True once its known fix has been tried


def _fail(key, title, session_id, why, note):
    """Record why a launch failed — unless we know how to fix it.

    Everything that goes wrong funnels through here so there is one answer to
    "does anyone know what this is". A failure we recognise gets its remedy
    applied straight away and never becomes a message; only something new to us
    is worth interrupting a person for.
    """
    if _recover(key, title, session_id, why):
        return
    with _LAUNCH_LOCK:
        rec = _LAUNCHES.get(key)
        if rec:
            rec['error'] = why
            _save_alerts()
    log(f'{note}: {why}' + ('' if rec else ' (no record to show it on)'))


def _recover(key, title, session_id, why):
    """Apply the known fix for a known failure. True if a retry is now running.

    One entry so far: a resume evicted from its own cloud bridge because another
    client holds it. Forking is the documented remedy and needs nothing from the
    user, so waiting to be told to press a button was just a slower way of
    reaching the same place. Deliberately once per session — if the copy is
    evicted too, that is a different situation and it goes to a person.
    """
    if why != BRIDGE_CONFLICT or not session_id:
        return False
    with _LAUNCH_LOCK:
        if _RECOVERED.get(session_id):
            return False
        _RECOVERED[session_id] = True
        _LAUNCHES[key] = {'started': time.time(), 'error': None}
        _LAUNCH_TITLES[key] = title
    log(f'{session_id} lost its bridge to another client — reopening as a copy')
    err = launch(session_id, title, fork=True)
    if err:
        with _LAUNCH_LOCK:
            _LAUNCHES[key] = {'started': time.time(), 'error': err}
            _save_alerts()
        log(f'could not reopen {session_id}: {err}')
        return True
    threading.Thread(target=_watch_fork, args=(key, title, session_id),
                     daemon=True).start()
    return True


def _watch_fork(key, title, session_id):
    """Wait for the forked copy, which comes up under a new id but the same name.

    The id it was resumed from is gone from this point on — the copy invents its
    own — so this matches on the title, the way a brand-new session is tracked.
    The dead original is hidden from the list automatically: a dead row whose
    title a live session already carries is dropped.
    """
    def up():
        return any(e.get('name') == title for e in live_sessions().values())

    deadline = time.time() + LAUNCH_TIMEOUT
    while time.time() < deadline:
        time.sleep(3)
        if up():
            with _LAUNCH_LOCK:
                _LAUNCHES.pop(key, None)
            log(f'reopened {title!r} as a copy of {session_id}')
            # The title matters here: the copy runs under an id this watcher
            # never learns, so its name is the only thing a Stop on it can be
            # recognised by.
            _watch_settle(key, session_id, up, title)
            return
        why = _why_it_stopped(session_id)
        if why:
            _fail(key, title, None, why, f'copy of {title!r} ended')
            return
    why = _debug_reason(session_id) or f'no sign of it after {LAUNCH_TIMEOUT}s'
    _fail(key, title, None, why, f'copy of {title!r} never registered')


def _watch_settle(key, log_key, still_up, title='', session_id=None):
    """Watch a session that just registered, and report it if it doesn't last.

    The launch record is dropped the moment a session appears, because that is
    when the page should stop showing it as starting. This puts the record back
    — carrying the same explanation an outright failure would have got — if the
    session vanishes again shortly after. Without it the one failure mode that
    reaches a person unexplained is the one that looked like it worked.

    This is also where a contested bridge lands in practice: the session really
    does come up, and is evicted a few seconds later. So a recoverable failure
    has to be recoverable from here too, not only from a launch that never
    started.
    """
    deadline = time.time() + SETTLE_TIMEOUT
    while time.time() < deadline:
        time.sleep(3)
        if still_up():
            continue
        # It is down because someone stopped it. That is the session doing what
        # was asked of it, not a launch that failed, and treating it as one both
        # raised an alert nobody needed and — for the one failure this server
        # fixes by itself — brought the session back.
        if stopped_on_purpose(session_id, key, title):
            with _LAUNCH_LOCK:
                _LAUNCHES.pop(key, None)
            log(f'{key} was stopped on purpose — not reporting it as a failure')
            return
        why = _why_it_stopped(log_key) or 'came up, then exited on its own'
        with _LAUNCH_LOCK:
            # A newer attempt already in flight owns the record; leave it alone
            # rather than replacing a live "starting" with a stale complaint.
            rec = _LAUNCHES.get(key)
            if rec and rec.get('error') is None:
                return
            _LAUNCHES[key] = {'started': time.time(), 'error': None}
        _fail(key, title or _LAUNCH_TITLES.get(key, ''), session_id, why,
              f'{key} did not stay up')
        return


def _watch_launch(session_id, title=''):
    """Clear the pending marker once the session registers, or record why not.

    The launch itself is fire-and-forget — `docker exec -d` says nothing about
    whether claude got as far as opening the transcript. This is what turns that
    into an answer the page can show.
    """
    deadline = time.time() + LAUNCH_TIMEOUT
    while time.time() < deadline:
        time.sleep(3)
        if session_id in live_sessions():
            with _LAUNCH_LOCK:
                _LAUNCHES.pop(session_id, None)
            log(f'resumed {session_id}')
            _watch_settle(session_id, session_id,
                          lambda: session_id in live_sessions(),
                          title, session_id)
            return
        # The launcher only writes its record once claude has exited, so this
        # file existing means the attempt is already over — no point sitting
        # out the rest of the timeout before saying so.
        why = _why_it_stopped(session_id)
        if why:
            _fail(session_id, title, session_id, why,
                  f'resume of {session_id} ended')
            return
    # Still running, or at least never wrote an exit record — so there is no
    # pty tail to read. The debug log is written as it goes, though, and a
    # session wedged on a contested bridge says so there long before it gives up.
    why = _debug_reason(session_id) or f'no sign of it after {LAUNCH_TIMEOUT}s'
    _fail(session_id, title, session_id, why,
          f'resume of {session_id} did not register within {LAUNCH_TIMEOUT}s')


def _record_refusal(key, title, message):
    """Pin the reason a launch never started.

    A refusal comes back as the response to the click, so it used to be shown
    as a toast and nothing else — six seconds for a message that is describing
    a blocked action, on a page that may not even be in front of anyone by then.
    It is a known reason a session failed to start, so it belongs with the rest.
    """
    with _LAUNCH_LOCK:
        _LAUNCHES[key] = {'started': time.time(), 'error': message}
        _LAUNCH_TITLES[key] = title
        _save_alerts()
    log(f'refused {key}: {message}')


def resume(session_id, title):
    """Bring a session up, bridged to the Claude app. Returns (ok, message)."""
    if not SESSION_ID_RE.match(session_id or ''):
        return False, 'Not a session id.'
    if session_id in live_sessions():
        return False, 'That session is already running.'
    if starting(session_id):
        return False, 'Already starting.'
    blocked = memory_gate()
    if blocked:
        _record_refusal(session_id, title or session_id[:8], blocked)
        return False, blocked

    # Asking for it back cancels the last Stop: from here a session that goes
    # down went down on its own, and should be reported that way.
    forget_stopped(session_id, title or '')
    with _LAUNCH_LOCK:
        _LAUNCHES[session_id] = {'started': time.time(), 'error': None}
        _LAUNCH_TITLES[session_id] = title or session_id[:8]
        # One automatic fork per attempt, not per lifetime: pressing Resume
        # again is a fresh request and deserves the same recovery the first one
        # got. The guard exists to stop a loop inside a single attempt.
        _RECOVERED.pop(session_id, None)
    log(f'resuming {session_id} ({title!r})')
    err = launch(session_id, title or session_id[:8])
    if err:
        with _LAUNCH_LOCK:
            _LAUNCHES[session_id]['error'] = err
        log(f'resume of {session_id} failed to start: {err}')
        return False, err
    threading.Thread(target=_watch_launch,
                     args=(session_id, title or session_id[:8]),
                     daemon=True).start()
    return True, 'Starting… it will appear in the Claude app when it is ready.'


TITLE_RE = re.compile(r'^[\w .+#/&()-]{1,60}$')


def _watch_new(title):
    """Wait for a freshly started session to name itself, then drop the marker.

    A new session has no id to watch for — it invents one — so this matches on
    the title instead. That is exactly why new_session() refuses a name already
    in use: two sessions sharing a title would make this ambiguous, and the page
    would show a pair of rows nobody can tell apart.
    """
    key = f'new:{title}'
    deadline = time.time() + LAUNCH_TIMEOUT
    while time.time() < deadline:
        time.sleep(3)
        if any(e.get('name') == title for e in live_sessions().values()):
            with _LAUNCH_LOCK:
                _LAUNCHES.pop(key, None)
            log(f'started new session {title!r}')
            _watch_settle(
                key, launch_key('', title),
                lambda: any(e.get('name') == title
                            for e in live_sessions().values()),
                title)
            return
        why = _why_it_stopped(launch_key('', title))
        if why:
            _fail(key, title, None, why, f'new session {title!r} ended')
            return
    why = (_debug_reason(launch_key('', title))
           or f'no sign of it after {LAUNCH_TIMEOUT}s')
    _fail(key, title, None, why,
          f'new session {title!r} did not register within {LAUNCH_TIMEOUT}s')


def new_session(title):
    """Start a brand-new session under `title`. Returns (ok, message).

    Same launch path as resume(), minus --resume. The title is not decoration:
    it is how the new session is found again, both by _watch_new below and by
    the page, so a blank or duplicate one would produce a session that exists
    but cannot be picked out of the list.
    """
    title = (title or '').strip()
    if not TITLE_RE.match(title):
        return False, 'Give it a name (letters, digits, spaces, 1-60 chars).'
    key = f'new:{title}'
    if any(e.get('name') == title for e in live_sessions().values()):
        return False, f'A session called “{title}” is already running.'
    if any(s['title'] == title for s in list_sessions_cached()):
        return False, f'“{title}” is already taken. Pick another name.'
    with _LAUNCH_LOCK:
        rec = _LAUNCHES.get(key)
        if rec and rec['error'] is None:
            return False, 'Already starting.'
    blocked = memory_gate()
    if blocked:
        _record_refusal(key, title, blocked)
        return False, blocked

    # Same as a resume: a name that was stopped a moment ago is being asked for
    # again, so a failure from here on is this launch's failure and must be said.
    forget_stopped(title)
    with _LAUNCH_LOCK:
        _LAUNCHES[key] = {'started': time.time(), 'error': None}
    log(f'starting new session {title!r}')
    err = launch('', title)
    if err:
        with _LAUNCH_LOCK:
            _LAUNCHES[key]['error'] = err
        log(f'new session {title!r} failed to start: {err}')
        return False, err
    threading.Thread(target=_watch_new, args=(title,), daemon=True).start()
    # The list is keyed off transcripts and the registry, neither of which knows
    # about this session yet; drop the cache so the next poll goes and looks.
    with _LIST_LOCK:
        _LIST_CACHE['value'] = None
    return True, f'Starting “{title}”… it will appear in the Claude app shortly.'


# -------------------------------------------------------------------- auth --

COOKIE_NAME = 'osmosis_sso'    # shared across every *.example.test admin surface

if not SSO_SIGNING_KEY:
    log('WARNING: SSO_SIGNING_KEY unset — cannot validate the login cookie')


def _sign(payload):
    return hmac.new(SSO_SIGNING_KEY.encode(), payload.encode(),
                    hashlib.sha256).hexdigest()


def cookie_valid(value):
    if not value or not SSO_SIGNING_KEY:
        return False
    try:
        raw = base64.urlsafe_b64decode(value.encode()).decode()
        user, exp, sig = raw.rsplit(':', 2)
    except Exception:
        return False
    if not hmac.compare_digest(sig, _sign(f'{user}:{exp}')):
        return False
    try:
        return int(exp) > int(time.time())
    except ValueError:
        return False


# -------------------------------------------------------------------- page --

# Sliders. The service is a control surface — a small panel of things you set
# and reset — and faders are the glyph that reads as "controls" at 16px, where
# anything with fine detail turns to mush. Inline SVG so the icon is one route
# with no binary asset to keep in sync.
#
# Two tracks with their handles at different positions: an icon of identical
# rows reads as a list or a hamburger menu, and the offset is what stops it.
# The handles stand across the tracks rather than sitting on them as round
# knobs — a knob the same colour as its track dissolves into it once the icon
# is 16 pixels wide, where a bar at right angles still reads. Every edge sits
# on a multiple of four so that at 16 pixels it lands on a whole pixel instead
# of blurring across two.
CONTROLS_GLYPH = (
    '<g fill="none" stroke="{ink}" stroke-width="6">'
    '<path d="M8 24h48"/><path d="M8 40h48"/></g>'
    '<rect x="20" y="14" width="8" height="20" fill="{ink}"/>'
    '<rect x="36" y="30" width="8" height="20" fill="{ink}"/>'
)

# Every app's icon is its own colour on its own night: the planner is warm
# orange, media violet, health green — and this page is pink, so the icon is
# too. It used to be a plain blue tile with a white glyph, a colour this
# service never uses anywhere else.
FAVICON = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
           '<rect width="64" height="64" rx="15" fill="#120E1A"/>'
           + CONTROLS_GLYPH.format(ink='#FF4D9D') + '</svg>')

# The home-screen app: the same glyph drawn full-bleed on the night, as PNGs because iPhone Safari
# ignores an SVG favicon and a phone's home screen wants bitmaps. The release publishes only this
# file, so they are baked in rather than shipped beside it. Regenerate them from FAVICON if it ever
# changes: the mark at full size for the touch icon and icon-192/512, at 75% for the maskable one
# (Android crops that to a circle), and a 32px transparent favicon.png.
ICON_PNGS = {name: base64.b64decode(data) for name, data in {
  '/favicon.png': (
    'iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAYAAABzenr0AAABjUlEQVR42u2XwS4DYRDHf/PZ'
    'Okgr8lVCOXASLhxwIw0voRp3b8DJyYnnoMFDkCZuKpFeKBcu1UO3EXWRNDsuSLqEtWpXxO+2'
    'u7M7Mzvz/TMjtJOwqaE8sIwwDaQB4Xso4KKcgldoNGsFoPXy8PXjNjk4gZE9kEl+FC3jaa7x'
    'UDt/DSCdzIyr4RgkTTTUxdN59+H2wkDWUeEgQucA/Srsw3Siy6YeVxCzStSIDPR0318ZMHli'
    'QjF589zt8SDMOIANYutmN9uu08WNToRgDWCIDxOncwAc/4310cVALwa187N1fdjeBrZ3SD+q'
    'dafx987vK8H2zdG7hmsjC4HsvnwS/SWI+Bi+/QNhCRvg7+uBoN0buw6E1Yl/HQitA58RVicC'
    '68CfPYYG8GL074ntzdQjnojbxnODykls+SslI3iF+GZSb1cg69jUZQmRqWiz17NGc2zWQLEl'
    'yBJQj7L2guSg2DIAbrNaEWUOtBxB6mVR5txmtcI7q7djU8N5RVcEnUGkryPrueqdIiXB2/Gv'
    '509Qg4czSFSKtwAAAABJRU5ErkJggg=='
  ),
  '/apple-touch-icon.png': (
    'iVBORw0KGgoAAAANSUhEUgAAALQAAAC0CAIAAACyr5FlAAAB70lEQVR42u3dsWlCQRzA4Ris'
    'LEQEm4BoCm0zQLCI6R3CBezMDKZzAYew1xQhA6Q1RSKWgliJpQsI8rgg3t33DXDI3Y93II//'
    'K9WrD3dwzr0tQByIA3EgDsSBOBAH4kAciAPEgTgQB+JAHIgDcSAOxIE4QByIA3EgDsSBOBAH'
    '4kAciAPEgTgQB+JAHIgDcRCZciw/dNTsdSuNkBVWh+108+nIE4zjtd55rj2GrPC1/xWHawVx'
    'IA7EgTgQB+JAHIgDxIE4EAfiQByIA3EgDsRBVkrhnyt/a/XH7RdbeVPe/z4m66UnB64VxIE4'
    'EAfiQByIA8SBOBAH4kAciANxIA6S8g8v+1zH/GkYPhNs8D1z5J4ciANxIA7EgTgQB8kq24JC'
    'sprPL45isprP71pBHIgDcSAOxIE4EAfiIHnR/EO62P1sjvuQFVaHrfNOMw6fhHWtIA7EgTgQ'
    'B+IAcXCBwfhpMhgf1wriQByIA3EgDsQB4kAciANxIA7EgTgQBwmKZjD+jchqPr8nB+JAHIgD'
    'cSAOxIE4EAfiQBwgDsSBOBAH4kAciIPY+XRoMVnN5/cOKa4VxIE4EAfiQByIA3EgDsQB4kAc'
    'iANxIA7EgTgQB+JAHCAOxIE4EAfiQByIA3EgDsQB4kAciANxIA7EgTgQB8k4ATbqRH4fYBIC'
    'AAAAAElFTkSuQmCC'
  ),
  '/icon-192.png': (
    'iVBORw0KGgoAAAANSUhEUgAAAMAAAADACAIAAADdvvtQAAABr0lEQVR42u3dwQmFMBBAwSie'
    'c4g3m7EyT1ZmQfZgD7oEl8wUIBIeK/jzzdTqVuCt2RIgIASEgBAQCAgBISAEBAJCQAgIAYGA'
    'EBACQkAgIASEgBAQAgIBISAEhIBAQAgIASEgEBACQkAICASEgBAQAkJAICAERD5Lxpu+9zPk'
    'Out1KMAEQkAICAGBgBAQAkJAICAEhIAQEAgIASEgBAQCQkAICAExsKnVLeRCURvd6SPqDwUm'
    'EAJCQAgIAYGAEBACQkAgIASEgBAQCAgBISAEBKWUwB2JPfnMrwmEgEBACAgBISAEBAKir8US'
    'fDfyi00TCAEhIASEgEBACAgBISAQEALix1L+FmYzvAmEgEBACAgBISAEBAKiL+eFDcp5YXiE'
    'ISAEBAJCQAgIAYGAEBACQkAgIASEgBAQCIhQKc8L+xuf+QUBISAEhIBAQAgIASEgEBACQkAI'
    'CASEgBAQAkJAlgABISBysqkeEwgBISAEBAJCQAgIAYGAEBACQkAgIASEgBAQCAgBISAEhIBA'
    'QAgIASEgEBACQkAICASEgBAQAgIBISAEhIAQEAgIASEgRvMARRAWLr6Y6LwAAAAASUVORK5C'
    'YII='
  ),
  '/icon-512.png': (
    'iVBORw0KGgoAAAANSUhEUgAAAgAAAAIACAIAAAB7GkOtAAAGAklEQVR42u3XsRHDIBBFQeNR'
    'TAAZzVAZEZVRED24Aicea+STdyuQPsGbSyW3BwD/52kCAAEAQAAAEAAABAAAAQBAAAAQAAAE'
    'AAABAEAAABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAEAQAAAEAAABAAA'
    'AQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAEA'
    'QAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAAB'
    'AEAAABAAAAQAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAAEAAABAAAAQBA'
    'AAAQAAAEAAABAEAAABAAAAQAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAA'
    'EAAABAAAAQBAAAD4hsME97b7DP39dQ2PCC4AAAQAAAEAQAAAEAAABAAAAQBAAAAEwAQAAgCA'
    'AAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIA'
    'gAAAIAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAA'
    'ACAAAAgAAAIAgAAAIAAA/y6V3EL/wO7TKwKXqGu4AAAQAAAEAAABAEAAABAAAAQAAAEAQAAA'
    'EAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAA'
    'AAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAEAQAAAEAAABAAAAQBAAACILJXc'
    'rHBju8/Q31/X8IjgAgBAAAAQAAAEAAABAEAAABAAAAQAQABMACAAAAgAAAIAgAAAIAAACAAA'
    'AgCAAAAgAAAIAAACAIAAACAAAAgAAGc6TADn2X2G/v66hkd0AQAgAAAIAAACAIAAACAAAAgA'
    'AAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIAIAAmABAAAAQAAAEAQAAAEAAA'
    'BAAAAQBAAAAQAAAEAIBfcZjg3uoaRgBcAAAIAIAAmABAAAAQAAAEAAABAEAAABAAAAQAAAEA'
    'QAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAQAAAEA4L1Ucgv9A7tPrwhcoq7hAgBAAAAQ'
    'AAAEAAABAEAAABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAAAQAAAEAQAAAEAAA'
    'BAAAAQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAAAQA'
    'AAEAQAAAEAAABAAAAQAgslRyswKcZPcZ+vvrGh7RBQCAAAAgAAAIAAACAIAAACAAAAgAAAIA'
    'gAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAgACYAEAAABAAAAQAAAEAQAAAEAAABAAA'
    'AQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAEAAABAAAAQAAAEA'
    'QAAAEAAABAAAAQBAAAAQAAAEAIDrpZKbFQBcAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAA'
    'AgCAAAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgAgAAAIAAACAIAAACAAAAgAAAIA'
    'gAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgAgAAAIAAACAIAA'
    'ACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCA'
    'AAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIAgAAA'
    'IAAACAAAAgCAAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAA'
    'AAgAAAIAwGdef8sYrhWcczsAAAAASUVORK5CYII='
  ),
  '/icon-maskable-512.png': (
    'iVBORw0KGgoAAAANSUhEUgAAAgAAAAIACAIAAAB7GkOtAAAF/ElEQVR42u3dsQ3DIBRF0RC5'
    'poCOZZiMiskYiB2yQKRYsq3g5JwJrEdx9SuHFMsDgP/zNAGAAAAgAAAIAAACAIAAACAAAAgA'
    'AAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACACAAAAgAAAIAAAC'
    'AIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACACA'
    'AAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIA'
    'gAAAIAAACAAAAgAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAA'
    'ACAAAAgAAAIAgAAAIAAACAAAAgAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAg'
    'AAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAIAAACAIAAACAAAAgAAAIAgAAAIAAA'
    'CAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAIAAACAIAAACAAAAgA'
    'AAIAwJ1tJmCPWftS35NH8yjgAgBAAAAQAAAEAAABAEAAAAQAAAEAQAAAEAAABAAAAQBAAAAQ'
    'AAAEAAABAEAAABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAEAQAAAEAAA'
    'BAAAAQBAAAAQAAAEAAABAEAAABAAAL4tpFiscKJZuxHgInk0I7gAABAAAAQAAAEAQAAAEAAA'
    'BABAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAQA'
    'AAEAQAAAEAAABAAAAQAQAAAEAAABAEAAAPgtIcViBT6atS/1PXk0jwIuAAAEAAABAEAAABAA'
    'AAQAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAQAgDVsJoDj/DENFwAAAgCAAAAgAAAI'
    'AAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAIAAACAAAAgAAAIAgAAAIAAA3NZm'
    'AvbIoxkBXAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAC8'
    'E1IsVjjRrN0IcBF/pnMBACAAAAgAAAIAgAAAIAAACAAAAgAgAAAIAAACAIAAACAAAAgAAAIA'
    'gAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgAgAAAIAAACAIAA'
    'APBzQorFCnDQrH2p78mjeRRcAAAIAAACAIAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAAC'
    'AIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAAAgAAAIAgAAAIAAACAAAAgCA'
    'AAAgAAAIAAACAIAAACAAAAgAAAIAwPVCisUKAC4AAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAE'
    'AAABAEAAABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABABAAAAQAAAEAQAAAEAAABAAA'
    'AQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABABAAAAQAAAEA'
    'QAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAAB'
    'AEAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAAEAAABAAAAQBA'
    'AAAQAAAEAAABAEAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAA'
    'EAAABAAAAQBAAAAQAAAEAAABAEAAAATABAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAg'
    'AAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAACAIAAACAAAAgAAAIAgAAAIAAA'
    '3MsLA1YYrqLVLZIAAAAASUVORK5CYII='
  ),
}.items()}

MANIFEST = json.dumps({
    'name': 'Sessions',
    'short_name': 'Sessions',
    'description': 'Resume, stop and start the Claude sessions in the workspace.',
    'start_url': '/',
    'scope': '/',
    'display': 'standalone',
    'orientation': 'portrait',
    'background_color': '#120E1A',
    'theme_color': '#120E1A',
    'icons': [
        {'src': '/icon-192.png', 'sizes': '192x192', 'type': 'image/png', 'purpose': 'any'},
        {'src': '/icon-512.png', 'sizes': '512x512', 'type': 'image/png', 'purpose': 'any'},
        {'src': '/icon-maskable-512.png', 'sizes': '512x512', 'type': 'image/png',
         'purpose': 'maskable'},
    ],
})

PAGE = r"""<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="dark">
<meta name="theme-color" content="#120E1A">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<link rel="icon" type="image/png" sizes="32x32" href="/favicon.png">
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Manrope:wght@300;500;800&display=swap" rel="stylesheet">
<title>Sessions</title>
<style>
/* ── Atmosphere ───────────────────────────────────────────────────────────
   The launcher at example.test is a field of coloured light with glass tiles
   floating on it, one light per service; the sign-in page is that room with a
   single tile, and the media library is it laid out to be worked in. This page
   is one of the tiles on that launcher, so it is the same room again — same
   night, same Manrope, same glass — with a card per session instead of a card
   per service.

   The launcher gives every service a colour and this one's is pink, so the
   field here is a violet-through-pink family: the launcher's Coder violet, a
   magenta of this page's own, and that pink. What makes a field read as light
   rather than as a wash is the hue spread between neighbours, so the three are
   cycled and no two adjacent pools share a hue — three pinks would collapse
   into flat magenta.

   Colour still means state, and each hue still has exactly one job — the jobs
   are unchanged, the hues are now the launcher's own:

     pink    you pressed something and it is happening — the primary button,
             the focus ring, the starting card, the letters a search matched.
             Never a state a session reached on its own.
     green   running. Idle and busy are the same green; busy pulses.
             Activity is carried by motion, not by a second colour.
     amber   the context window is filling up.
     ember   something failed — and the button that stops a running session,
             which is the one action that takes something away.
     violet  unlit: not running. The card is still there, its light is not.

   Most visits happen on a phone, so the touch build is not the desktop one
   shrunk: it drops hover, turns the resting light up to compensate, presses
   under the thumb, and gives up backdrop blur to save the battery. Every such
   departure is marked "Touch:" below. */
:root{
  --night:#120E1A; --text:#F1EDF7; --soft:#A79FBC;
  --rose:#FF4D9D;    /* this service's colour on the launcher — interaction */
  --violet:#7C5CFF;  /* launcher's Coder — the cold end of the family */
  --orchid:#C24BFF;  /* this page's own third hue, so the field is a family */
  --live:#55C157;    /* launcher's Home — a running session */
  --amber:#FFA426;   /* launcher's Media — the context window filling */
  --ember:#FF5A3C;   /* launcher's Age — a failure, and what stops a session */
  --deep:#3D0722;    /* the dark the rose is mixed into for solid fills */
  --glass:rgba(28,22,40,.88);   /* what floats over the page rather than on it */
}
*{box-sizing:border-box}
/* One keyboard focus ring for the whole page, in the colour that means "this
   is what you are about to press". The browser's own ring is white, which on a
   page this dark is the only thing louder than the primary button. */
:focus-visible{outline:2px solid var(--rose);outline-offset:2px}
html,body{margin:0}
html{background:var(--night)}
body{
  background:var(--night);color:var(--text);
  font-family:'Manrope',system-ui,-apple-system,sans-serif;
  font-weight:300;font-size:15px;line-height:1.5;
  -webkit-font-smoothing:antialiased;
  position:relative;overflow-x:hidden;
  /* Touch: dvh, so hiding the iOS address bar doesn't leave the layout short
     by exactly the height of the address bar. env() keeps content clear of the
     notch and the home indicator under viewport-fit=cover. */
  min-height:100vh;
  min-height:100dvh;
  display:flex;flex-direction:column;
  padding:
    calc(clamp(20px,4vw,44px) + env(safe-area-inset-top))
    calc(clamp(14px,3.4vw,40px) + env(safe-area-inset-right))
    calc(clamp(22px,4vw,40px) + env(safe-area-inset-bottom))
    calc(clamp(14px,3.4vw,40px) + env(safe-area-inset-left));
  -webkit-tap-highlight-color:transparent;
}

/* ── the light field ─────────────────────────────────────────────────────
   Seven sources at the launcher's own positions and mix levels, in this
   page's family. */
.field{
  position:fixed;inset:-25%;z-index:0;pointer-events:none;
  background:
    radial-gradient(28% 32% at 24% 22%, color-mix(in srgb, var(--violet) 44%, transparent) 0%, transparent 70%),
    radial-gradient(28% 32% at 76% 20%, color-mix(in srgb, var(--rose)   44%, transparent) 0%, transparent 70%),
    radial-gradient(22% 26% at 16% 52%, color-mix(in srgb, var(--orchid) 40%, transparent) 0%, transparent 70%),
    radial-gradient(22% 26% at 50% 50%, color-mix(in srgb, var(--violet) 34%, transparent) 0%, transparent 70%),
    radial-gradient(22% 26% at 84% 52%, color-mix(in srgb, var(--rose)   42%, transparent) 0%, transparent 70%),
    radial-gradient(28% 32% at 24% 82%, color-mix(in srgb, var(--orchid) 46%, transparent) 0%, transparent 70%),
    radial-gradient(28% 32% at 76% 84%, color-mix(in srgb, var(--violet) 42%, transparent) 0%, transparent 70%);
  filter:blur(46px) saturate(125%);
  opacity:.5;
  will-change:transform;
  animation:drift 48s ease-in-out infinite alternate;
}
@keyframes drift{
  from{transform:translate3d(-2%,-1%,0) scale(1.02)}
  to  {transform:translate3d(3%,2%,0) scale(1.1)}
}
/* Nothing should animate in a tab you are not looking at. */
.field.rest{animation-play-state:paused}

.wrap{position:relative;z-index:1;flex:1;
  max-width:1180px;width:100%;margin:0 auto}

/* ── header ───────────────────────────────────────────────────────────── */
header{display:flex;align-items:flex-start;justify-content:space-between;
  gap:14px;margin-bottom:clamp(16px,2.6vw,26px)}
.mark{font-size:clamp(26px,5vw,40px);font-weight:800;letter-spacing:-.035em;
  margin:0}
/* The line under the wordmark carries the fleet summary the header used to
   hold in a chip. Named tagline, not tag: .tag is the helper marker on a card,
   and the two would collide. */
.tagline{margin:5px 0 0;font-size:clamp(12.5px,2vw,15px);font-weight:300;
  color:var(--soft);font-variant-numeric:tabular-nums;
  min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.head{min-width:0}

/* + New is a glass chip in shape; .add lights it in Resume's pink, since
   starting a session and resuming one are the same kind of action. */
button{font-family:inherit}
.ghost{flex:none;margin-top:4px;
  display:inline-flex;align-items:center;height:34px;padding:0 13px;
  border-radius:11px;cursor:pointer;touch-action:manipulation;
  font-size:12.5px;font-weight:500;color:var(--soft);
  background:rgba(255,255,255,.04);
  border:1px solid rgba(255,255,255,.10);
  transition:color .22s ease,border-color .22s ease,background .22s ease}
.ghost:hover,.ghost:focus-visible{color:var(--text);
  border-color:color-mix(in srgb,var(--rose) 50%,transparent);
  background:rgba(255,255,255,.07)}

/* Stop all wears the same ember as each card's Stop, so the two read as one
   action at two sizes. */
.tools{flex:none;display:flex;gap:8px}
.ghost.add{color:var(--night);font-weight:700;
  background:color-mix(in srgb,var(--rose) 88%,var(--deep));
  border-color:color-mix(in srgb,var(--rose) 70%,transparent)}
.ghost.add:hover,.ghost.add:focus-visible{color:var(--night);
  background:var(--rose);border-color:var(--rose);
  box-shadow:0 0 26px color-mix(in srgb,var(--rose) 40%,transparent)}
.ghost[hidden]{display:none}
.ghost.warn{color:color-mix(in srgb,var(--ember) 66%,var(--text));
  background:color-mix(in srgb,var(--ember) 13%,transparent);
  border-color:color-mix(in srgb,var(--ember) 34%,transparent)}
.ghost.warn:hover,.ghost.warn:focus-visible{
  background:var(--ember);border-color:var(--ember);color:var(--night);
  box-shadow:0 0 26px color-mix(in srgb,var(--ember) 34%,transparent)}

main{padding-bottom:72px}

/* ── search ───────────────────────────────────────────────────────────── */
#find{position:relative;display:flex;align-items:center;gap:9px;
  margin:0 0 14px;padding:0 8px 0 14px;height:46px;
  background:rgba(255,255,255,.045);
  border:1px solid rgba(255,255,255,.12);border-radius:14px;
  transition:border-color .22s ease,background .22s ease,box-shadow .22s ease}
#find:focus-within{
  border-color:color-mix(in srgb,var(--rose) 65%,transparent);
  background:rgba(255,255,255,.07);
  box-shadow:0 0 0 4px color-mix(in srgb,var(--rose) 14%,transparent)}
#find>svg{width:16px;height:16px;flex:none;color:var(--soft);
  transition:color .22s ease}
#find:focus-within>svg{color:var(--rose)}
/* 16px, not smaller: iOS Safari force-zooms the page when a focused input is
   under 16px, and the viewport sets no maximum-scale to bound it, so it stays
   zoomed until the user pinches back out. */
#q{flex:1;min-width:0;border:0;outline:0;background:none;color:var(--text);
  font-family:inherit;font-size:16px;font-weight:500;padding:0}
#q::placeholder{color:var(--soft);font-weight:300}
/* Safari and Chrome draw their own clear button in a search field, in their
   own place and their own grey. This page has one of its own. */
#q::-webkit-search-cancel-button{-webkit-appearance:none;appearance:none}
#count{flex:none;color:var(--soft);font-size:11.5px;font-weight:500;
  font-variant-numeric:tabular-nums}
#count:empty{display:none}
/* Only there when there is something to clear — an × over an empty field is a
   control that does nothing. */
#clear{flex:none;width:30px;height:30px;display:grid;place-items:center;
  border:0;border-radius:9px;background:none;cursor:pointer;
  color:var(--soft);font-family:inherit;font-size:17px;line-height:1;
  transition:color .18s ease,background .18s ease}
#clear:hover,#clear:focus-visible{color:var(--text);
  background:rgba(255,255,255,.08)}
#clear[hidden]{display:none}

/* ── the cards ────────────────────────────────────────────────────────────
   One card layout at every width — two-up on the phone, filling out into more
   columns as the screen allows. The card is a grid of named areas over the
   same DOM the list used, so there is still only one markup path. The rows are
   auto/auto/auto/1fr/auto: cards stretch to the tallest in their grid row and
   the slack collects above the button, so every button in a row lines up. */
#list{display:grid;gap:10px;grid-template-columns:repeat(2,minmax(0,1fr))}

.row{
  position:relative;isolation:isolate;overflow:hidden;
  --c:var(--violet);--lit:.06;      /* not running: the tile is there, unlit */
  padding:13px 14px;border-radius:20px;
  background:rgba(255,255,255,.045);
  border:1px solid rgba(255,255,255,.10);
  -webkit-backdrop-filter:blur(18px) saturate(160%);
  backdrop-filter:blur(18px) saturate(160%);
  display:grid;grid-template-columns:auto 1fr;
  grid-template-rows:auto auto auto auto 1fr auto;
  grid-template-areas:
    "dot   title"
    "tag   tag"
    "num   num"
    "gauge gauge"
    "facts facts"
    "btn   btn";
  transition:border-color .32s ease,background .32s ease}
/* Its own light, held behind the glass, the way each launcher tile carries its
   service's colour — except that here the colour is not the session's identity
   but its state, so which sessions are running reads across a whole grid
   without reading a word of any of them. */
.row::before{content:'';position:absolute;z-index:-1;inset:-40%;
  background:radial-gradient(50% 50% at 30% 110%,var(--c) 0%,transparent 68%);
  opacity:var(--lit);transition:opacity .32s ease}
.row.on{--c:var(--live);--lit:.30;
  border-color:color-mix(in srgb,var(--live) 40%,transparent)}
.row.starting{--c:var(--rose);--lit:.32;
  border-color:color-mix(in srgb,var(--rose) 45%,transparent)}
/* A launch that died is a failure, which is the one thing ember is for. */
.row.bad{--c:var(--ember);--lit:.30;
  border-color:color-mix(in srgb,var(--ember) 40%,transparent)}

/* The launcher's pip, doing the launcher's job. */
.dot{grid-area:dot;width:7px;height:7px;border-radius:50%;
  background:color-mix(in srgb,var(--soft) 38%,transparent);
  align-self:start;margin:7px 9px 0 0}
.dot.on{background:var(--live);box-shadow:0 0 8px var(--live)}
/* Busy is the same green as idle, pulsing. It is one thing in two states, so
   it gets one colour and the movement says which state. */
.dot.busy{background:var(--live);box-shadow:0 0 8px var(--live);
  animation:pulse 1.6s ease-in-out infinite}
.dot.starting{background:var(--rose);box-shadow:0 0 8px var(--rose);
  animation:pulse 1.6s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
@media (prefers-reduced-motion:reduce){.dot{animation:none!important}}

/* display:contents dissolves the wrapper so its children land in the card's
   grid directly. */
.meta{display:contents}
.title{grid-area:title;font-size:14px;font-weight:800;letter-spacing:-.025em;
  line-height:1.25;
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;
  overflow:hidden}
.facts{grid-area:facts;align-self:start;color:var(--soft);
  font-size:11.5px;font-weight:300;margin-top:9px;line-height:1.45;
  font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.facts .err{color:color-mix(in srgb,var(--ember) 62%,var(--text));font-weight:500}

/* The card's hero: the one number anyone opens this page to read. */
.ctxbig{grid-area:num;margin-top:11px;
  font-size:28px;font-weight:800;letter-spacing:-.04em;line-height:1;
  font-variant-numeric:tabular-nums}
/* Ember only past the wall, so it stays rare enough to mean something. Amber
   lives on the gauge alone — one signal per fact. */
.ctxbig.over{color:var(--ember)}
.ctxbig.none{color:var(--soft);font-size:18px;font-weight:500;letter-spacing:-.01em}
.ctxbig.compacted{color:var(--live);font-size:15px;letter-spacing:-.015em}
.ctxbig .unit{font-size:10px;font-weight:500;color:var(--soft);
  letter-spacing:.06em;text-transform:uppercase;margin-left:5px}

.gauge{grid-area:gauge;margin-top:9px;height:4px;border-radius:999px;
  background:rgba(255,255,255,.10);overflow:hidden}
.gauge.none{visibility:hidden}
.gauge i{display:block;height:100%;border-radius:999px;
  background:var(--live);box-shadow:0 0 10px color-mix(in srgb,var(--live) 55%,transparent);
  transition:width .45s ease}
.gauge i.fill{background:var(--amber);
  box-shadow:0 0 10px color-mix(in srgb,var(--amber) 55%,transparent)}
.gauge i.over{background:var(--ember);
  box-shadow:0 0 10px color-mix(in srgb,var(--ember) 55%,transparent)}
@media (prefers-reduced-motion:reduce){.gauge i{transition:none}}

/* The launcher's label, on the one card that needs a word of explanation. */
.tag{grid-area:tag;justify-self:start;margin-top:6px;
  padding:1px 7px;border-radius:999px;
  background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.10);
  color:var(--soft);
  font-size:9.5px;font-weight:500;letter-spacing:.16em;text-transform:uppercase}

/* ── the card's action ───────────────────────────────────────────────────
   The card is dark and its action is the light — which is the launcher's own
   logic, one step in. */
.row>button{grid-area:btn;margin-top:12px;width:100%;height:36px;
  border-radius:12px;cursor:pointer;touch-action:manipulation;
  font-family:inherit;font-size:12.5px;font-weight:800;letter-spacing:-.01em;
  border:1px solid transparent;
  transition:background .22s ease,border-color .22s ease,color .22s ease,
             box-shadow .22s ease,transform .22s cubic-bezier(.2,.8,.3,1)}
button.go{color:var(--night);
  background:color-mix(in srgb,var(--rose) 88%,var(--deep));
  border-color:color-mix(in srgb,var(--rose) 70%,transparent)}
button.go:hover:not(:disabled),button.go:focus-visible:not(:disabled){
  background:var(--rose);
  box-shadow:0 0 26px color-mix(in srgb,var(--rose) 40%,transparent);
  transform:translateY(-1px)}
/* Stop reads ember at rest — it is the button that takes a running thing away,
   and it should look like it before the pointer arrives. It is a lit outline
   rather than a fill because stopping keeps the session's history and can be
   undone by resuming; the solid ember is saved for the press in the dialog
   that actually does it. Hovering fills it, which is the same ember arriving
   one step early. */
button.stop{color:color-mix(in srgb,var(--ember) 66%,var(--text));
  background:color-mix(in srgb,var(--ember) 13%,transparent);
  border-color:color-mix(in srgb,var(--ember) 34%,transparent)}
button.stop:hover:not(:disabled),button.stop:focus-visible:not(:disabled){
  background:var(--ember);border-color:var(--ember);color:var(--night);
  box-shadow:0 0 26px color-mix(in srgb,var(--ember) 34%,transparent)}
/* Touch: a finger has no hover, so the press carries the feedback. */
button:active:not(:disabled){transform:scale(.985);transition-duration:90ms}
/* Waiting is the resting state of a press that landed, not an error — so it
   goes quiet rather than looking broken. Last, so it wins over both fills. */
button:disabled{cursor:default;color:var(--soft);
  background:rgba(255,255,255,.05);border-color:rgba(255,255,255,.10);
  box-shadow:none;transform:none}

/* The letters that answered what was typed. Pink, because this is the page
   responding to a keystroke — the same job the colour has everywhere else —
   and lit, because in this room that is what responding looks like. */
.title mark{background:none;color:var(--rose);
  text-shadow:0 0 14px color-mix(in srgb,var(--rose) 50%,transparent)}

#empty{color:var(--soft);text-align:center;padding:44px 0;
  font-size:13.5px;font-weight:300}

/* ── dialogs ──────────────────────────────────────────────────────────────
   Native <dialog>: it brings the modal focus trap, Esc-to-close and the
   top-layer stacking with it, none of which is worth reimplementing here. It
   floats over the light rather than sitting in it, so it is a solid pane of
   the same glass rather than the near-transparent kind the cards use. */
dialog{border:1px solid rgba(255,255,255,.14);border-radius:20px;
  background:var(--glass);
  -webkit-backdrop-filter:blur(22px) saturate(150%);
  backdrop-filter:blur(22px) saturate(150%);
  color:var(--text);padding:0;max-width:min(92vw,400px);width:100%;
  box-shadow:0 24px 70px rgba(0,0,0,.55)}
dialog::backdrop{background:rgba(9,6,14,.72);
  -webkit-backdrop-filter:blur(6px);backdrop-filter:blur(6px)}
dialog .body{padding:22px 22px 0}
dialog h2{margin:0 0 7px;font-size:18px;font-weight:800;letter-spacing:-.03em}
dialog p{margin:0;color:var(--soft);font-size:13.5px;font-weight:300;
  line-height:1.5}
dialog p strong{color:var(--text);font-weight:500}
dialog input{width:100%;margin-top:16px;height:46px;padding:0 14px;
  font-family:inherit;font-size:16px;font-weight:500;color:var(--text);
  background:rgba(255,255,255,.045);
  border:1px solid rgba(255,255,255,.12);border-radius:14px;outline:none;
  transition:border-color .22s ease,background .22s ease,box-shadow .22s ease}
dialog input::placeholder{color:var(--soft);font-weight:300}
dialog input:focus{border-color:color-mix(in srgb,var(--rose) 65%,transparent);
  background:rgba(255,255,255,.07);
  box-shadow:0 0 0 4px color-mix(in srgb,var(--rose) 14%,transparent)}
dialog .actions{display:flex;gap:8px;justify-content:flex-end;
  padding:20px 22px 22px}
dialog .actions button{height:38px;padding:0 16px;border-radius:12px;
  cursor:pointer;touch-action:manipulation;
  font-size:13px;font-weight:800;letter-spacing:-.01em;
  color:var(--soft);background:rgba(255,255,255,.05);
  border:1px solid rgba(255,255,255,.12);
  transition:background .22s ease,border-color .22s ease,color .22s ease,
             box-shadow .22s ease,transform .22s cubic-bezier(.2,.8,.3,1)}
dialog .actions button:hover{color:var(--text);background:rgba(255,255,255,.09)}
dialog .actions button.go{color:var(--night);
  background:color-mix(in srgb,var(--rose) 88%,var(--deep));
  border-color:color-mix(in srgb,var(--rose) 70%,transparent)}
/* The confirming button in the stop dialog, which is a different thing from
   the Stop in a row: by the time it is on screen the warning has been read and
   this is the press that does it. That one is solid. */
dialog .actions button.danger{color:var(--night);
  background:color-mix(in srgb,var(--ember) 90%,#3D1200);
  border-color:color-mix(in srgb,var(--ember) 70%,transparent)}
dialog .actions button.danger:hover{background:var(--ember);
  box-shadow:0 0 26px color-mix(in srgb,var(--ember) 40%,transparent);
  transform:translateY(-1px)}

/* ── wider screens ────────────────────────────────────────────────────────
   Only sizes and column counts change from here down; the card's structure is
   the same one the phone gets. The hero is the context number because "how
   full is this session" is the question this page exists to answer — it is
   what decides which session to stop and which to resume — so it is the
   biggest thing on the card, over a gauge scaled to the 200k window. Fifteen
   cards then read as a row of fuel gauges you can scan in one pass, instead of
   fifteen paragraphs of identical grey. */
@media (min-width:560px){
  /* Capped rather than full-bleed: a search field as wide as the whole grid
     reads as a page-wide input for something else entirely. */
  #find{max-width:380px;margin-bottom:16px}
  #list{gap:12px;grid-template-columns:repeat(auto-fill,minmax(232px,1fr))}
  .row{padding:15px 16px}
  .row .title{font-size:15px}
  .row .ctxbig{margin-top:14px;font-size:33px}
  .row .ctxbig.none{font-size:20px}
  .row .ctxbig.compacted{font-size:17px}
  .row .ctxbig .unit{font-size:11px}
  .row .facts{font-size:12px;margin-top:11px}
}

@media (min-width:860px){
  .wrap{max-width:1440px}
  #find{max-width:440px}
  #list{gap:14px;grid-template-columns:repeat(auto-fill,minmax(304px,1fr))}

  .row{padding:17px 19px}
  /* Reaching for a card brightens its own light rather than lifting it: the
     cards are not links, and a tile that rises under the pointer says it can
     be pressed when only the button inside it can. */
  .row:hover{background:rgba(255,255,255,.07);
    border-color:color-mix(in srgb,var(--c) 55%,rgba(255,255,255,.16))}
  .row:hover::before{opacity:calc(var(--lit) + .16)}

  /* Wide enough for the tag to sit beside the title again instead of taking a
     line of its own. */
  .row{grid-template-columns:auto 1fr auto;
    grid-template-rows:auto auto auto 1fr auto;
    grid-template-areas:
      "dot   title tag"
      "num   num   num"
      "gauge gauge gauge"
      "facts facts facts"
      "btn   btn   btn"}
  .row>.dot{margin:8px 10px 0 0}
  .row .title{font-size:16px}
  .row .tag{justify-self:end;margin-top:2px}

  .row .ctxbig{margin-top:17px;font-size:38px}
  .row .ctxbig.none{font-size:22px}
  .row .ctxbig.compacted{font-size:19px}
  .row .ctxbig .unit{font-size:12px;margin-left:6px}

  .row .gauge{margin-top:12px;height:5px}
  .row .facts{font-size:12.5px;margin-top:12px}
  .row>button{margin-top:16px;height:38px;font-size:13px}
}

/* Touch: with no hover state to reveal them the lights sit higher at rest,
   otherwise a phone only ever sees the dimmest version of the design. And a
   grid of backdrop-filtered cards over an animating backdrop is the one
   genuinely expensive thing on this page — it re-composites every blur every
   frame, which shows up as jank and battery. The field behind is already soft,
   so opaque glass costs almost nothing visually. */
@media (hover:none){
  .row{-webkit-backdrop-filter:none;backdrop-filter:none;
    background:rgba(28,22,40,.42);border-color:rgba(255,255,255,.13);--lit:.11}
  .row.on{--lit:.40}
  .row.starting{--lit:.42}
  .row.bad{--lit:.40}
  .row:active{background:rgba(38,30,54,.52)}
}

@media (prefers-reduced-motion:reduce){
  .field{animation:none}
  button:hover:not(:disabled),button:active:not(:disabled){transform:none}
}

/* ── what floats over the list ────────────────────────────────────────────
   Everything that floats lives in ONE bottom-anchored stack. They used to be
   anchored to opposite edges to keep them from colliding, which put the
   transient toast at the top of the screen — furthest from the thumb on the
   phone this is mostly driven from. Stacking them instead means both sit where
   they can be read and reached, and they can no longer overlap because they
   are laid out by the same flex column. */
#floats{position:fixed;left:0;right:0;z-index:30;max-width:760px;margin:0 auto;
  bottom:calc(24px + env(safe-area-inset-bottom));
  display:flex;flex-direction:column;gap:8px;align-items:center;
  padding:0 14px;pointer-events:none}

/* Launch failures are pinned, not toasted. A resume can take a minute and a
   half to be declared dead, by which point the phone that started it is in a
   pocket — a message that fades after six seconds is a message nobody reads.
   These sit at the bottom until the × is pressed, and pressing it drops the
   record on the server so a reload does not resurrect it. They are last in the
   stack, so they stay glued to the bottom edge and a toast appearing above
   them does not shift them under a thumb already reaching for the ×.

   The lit left edge is the shape media.example.test gives a message that is
   telling you something went wrong. */
#alerts{width:100%;display:flex;flex-direction:column;gap:8px;align-items:stretch}
.alert{pointer-events:auto;width:100%;
  display:flex;gap:12px;align-items:center;
  padding:12px 12px 12px 14px;border-radius:14px;
  font-size:13px;font-weight:500;line-height:1.45;color:var(--text);
  background:var(--glass);
  -webkit-backdrop-filter:blur(18px) saturate(150%);
  backdrop-filter:blur(18px) saturate(150%);
  border:1px solid color-mix(in srgb,var(--ember) 32%,transparent);
  border-left:3px solid var(--ember);
  box-shadow:0 14px 40px rgba(0,0,0,.45)}
.alert .body{flex:1;min-width:0}
.alert .who{font-weight:800;letter-spacing:-.015em}
.alert .what{color:var(--soft);font-weight:300}
.alert button{flex:none;width:28px;height:28px;display:grid;place-items:center;
  background:none;border:0;color:var(--soft);font-size:17px;line-height:1;
  cursor:pointer;border-radius:9px;
  transition:color .18s ease,background .18s ease}
.alert button:hover{color:var(--ember);
  background:color-mix(in srgb,var(--ember) 14%,transparent)}

/* The transient toast. Shrink-wrapped around its text and centred, so it reads
   as a passing message rather than another card — the pinned alerts below it
   are the ones sized like rows. It is deliberately colourless when it works:
   it is information, not a state something reached. */
#msg{pointer-events:auto;max-width:100%;
  padding:11px 15px;border-radius:14px;
  font-size:13px;font-weight:500;line-height:1.45;color:var(--text);
  background:var(--glass);
  -webkit-backdrop-filter:blur(18px) saturate(150%);
  backdrop-filter:blur(18px) saturate(150%);
  border:1px solid rgba(255,255,255,.13);
  border-left:3px solid rgba(255,255,255,.22);
  box-shadow:0 14px 40px rgba(0,0,0,.45);display:none}
#msg.bad{color:color-mix(in srgb,var(--ember) 60%,var(--text));
  border-color:color-mix(in srgb,var(--ember) 32%,transparent);
  border-left-color:var(--ember);
  background:rgba(44,20,26,.9)}

/* The fleet's build-version chip, copied rule-for-rule from example.test so
   this service's corner looks like every other one. Deliberately NOT themed
   off this page's vars: the whole point is that it is the same object on all
   13 services, so it carries its own light/dark colours. */
#osmosis-ver{position:fixed;left:0;bottom:0;z-index:2147483000;padding:2px 5px;
  border-top-right-radius:4px;background:#fff;
  border-top:1px solid rgba(0,0,0,.12);border-right:1px solid rgba(0,0,0,.12);
  box-shadow:0 -1px 3px rgba(0,0,0,.06);
  font:600 10px/1.2 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  letter-spacing:.02em;color:#1a7f37;user-select:none;pointer-events:none}
#osmosis-ver.stale{color:#d1242f}
@media (prefers-color-scheme:dark){
  #osmosis-ver{background:#0F172A;border-top-color:rgba(255,255,255,.14);
    border-right-color:rgba(255,255,255,.14);color:#3FB950}
  #osmosis-ver.stale{color:#F87171}
}
/* This page is dark whatever the OS says, so the chip has to be too — the
   shared block above only goes dark under prefers-color-scheme. Same override
   example.test carries for the same reason. */
#osmosis-ver{background:#1A1426;border-top-color:rgba(255,255,255,.14);
  border-right-color:rgba(255,255,255,.14);color:#3FB950;box-shadow:none;
  margin-bottom:env(safe-area-inset-bottom)}
#osmosis-ver.stale{color:#F87171}
</style>
<div class="field" id="field"></div>
<div class="wrap">
<header>
  <div class="head">
    <h1 class="mark">Sessions</h1>
    <p class="tagline" id="sub"></p>
  </div>
  <div class="tools">
    <button id="stopall" class="ghost warn" hidden
            title="Stop every running session">Stop all</button>
    <button id="new" class="ghost add" title="Start a new session">+ New</button>
  </div>
</header>
<main>
  <div id="find">
    <svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor"
         stroke-width="2" stroke-linecap="round">
      <circle cx="11" cy="11" r="7"/><path d="M16.5 16.5 21 21"/>
    </svg>
    <input id="q" type="search" autocomplete="off" spellcheck="false"
           enterkeyhint="search" aria-label="Search sessions"
           placeholder="Search sessions">
    <span id="count" aria-live="polite"></span>
    <button id="clear" type="button" hidden aria-label="Clear search"
            title="Clear search">&times;</button>
  </div>
  <div id="list"></div><div id="empty" hidden>No sessions yet.</div>
</main>
</div>
<dialog id="newdlg">
  <form method="dialog">
    <div class="body">
      <h2>New session</h2>
      <p>Starts a fresh Claude session on the VPS, bridged to the app.</p>
      <input id="newname" maxlength="60" placeholder="Name, e.g. Cart"
             autocomplete="off" autocapitalize="words" spellcheck="false">
    </div>
    <div class="actions">
      <button value="cancel">Cancel</button>
      <button value="ok" class="go" id="newok">Start</button>
    </div>
  </form>
</dialog>

<dialog id="confirmdlg">
  <form method="dialog">
    <div class="body"><h2 id="cfTitle"></h2><p id="cfBody"></p></div>
    <div class="actions">
      <button value="cancel">Cancel</button>
      <button value="ok" class="go" id="cfOk">OK</button>
    </div>
  </form>
</dialog>

<div id="floats"><div id="msg"></div><div id="alerts"></div></div>
<div id="osmosis-ver">__OSMOSIS_VERSION__</div>
<script>
const BAKED = '__OSMOSIS_VERSION__';
const verEl = document.getElementById('osmosis-ver');
verEl.title = 'Version ' + BAKED;

// Same wording the rest of the fleet uses. Driven by the session poll, which
// already carries the running version, plus a slow /version.json check so the
// chip still goes red on a tab that is backgrounded or logged out.
function markStale(live) {
  if (!live) return;
  const stale = live !== BAKED;
  verEl.classList.toggle('stale', stale);
  verEl.title = stale
    ? 'Running ' + live + '; this tab has cached ' + BAKED + '. Reload to update.'
    : 'Version ' + BAKED + ' (latest)';
}
function checkVersion() {
  fetch('/version.json?t=' + Date.now(), {cache: 'no-store'})
    .then(r => r.ok ? r.json() : null)
    .then(d => { if (d && d.version) markStale(d.version); })
    .catch(() => {});
}
checkVersion();
setInterval(checkVersion, 60000);
const list = document.getElementById('list');
const msgEl = document.getElementById('msg');
let busy = false, timer = null;
// The last list the server sent, so a click can repaint from it immediately
// instead of waiting for the next poll to come back.
let lastSessions = [];

function toast(text, bad) {
  msgEl.textContent = text;
  msgEl.classList.toggle('bad', !!bad);
  msgEl.style.display = 'block';
  clearTimeout(msgEl._t);
  msgEl._t = setTimeout(() => { msgEl.style.display = 'none'; }, 6000);
}

function ago(ts) {
  if (!ts) return '';
  const m = Math.max(0, (Date.now() / 1000 - ts) / 60);
  if (m < 60) return Math.round(m) + 'm ago';
  if (m < 60 * 48) return Math.round(m / 60) + 'h ago';
  return Math.round(m / 1440) + 'd ago';
}

function esc(t) {
  const d = document.createElement('div');
  d.textContent = t;
  return d.innerHTML;
}

// The window every session runs in. One number, one place, so the text label
// and the gauge can never disagree about what counts as full.
const CTX_MAX = 200000;
function ctxTone(n) {
  if (n >= CTX_MAX) return 'over';
  if (n >= 140000) return 'fill';
  return 'ok';
}

// The card's hero: how much of the window this session has already spent. -1 is
// a session that has been compacted and 0 is one that has not said yet, and
// neither is a quantity, so neither gets a gauge reading.
function ctxHero(n) {
  if (n === -1) return '<div class="ctxbig compacted">compacted</div>';
  if (!n) return '<div class="ctxbig none">\u2014</div>';
  return '<div class="ctxbig ' + ctxTone(n) + '">' + Math.round(n / 1000) + 'k' +
         '<span class="unit">of 200k</span></div>';
}
function ctxGauge(n) {
  const pct = n > 0 ? Math.min(100, n / (CTX_MAX / 100)) : 0;
  // No reading is not a reading of zero, so an unknown session gets no track:
  // drawing one would claim a scale that does not apply to it. The space it
  // would have taken stays, so its card still lines up with its neighbours.
  return '<div class="gauge' + (n > 0 ? '' : ' none') + '"><i class="' +
         (n > 0 ? ctxTone(n) : 'ok') +
         '" style="width:' + pct.toFixed(1) + '%"></i></div>';
}

// Rebuilt from the server's list on every poll, but only when it has actually
// changed: re-creating the nodes each time would fight the user for the × and
// restart the entry animation every five seconds.
let alertSig = '';
function renderAlerts(items) {
  const sig = items.map(a => a.key + '\u0000' + a.message).join('\u0001');
  if (sig === alertSig) return;
  alertSig = sig;
  const box = document.getElementById('alerts');
  box.innerHTML = '';
  for (const a of items) {
    const el = document.createElement('div');
    el.className = 'alert';
    const body = document.createElement('div');
    body.className = 'body';
    body.innerHTML = '<span class="who"></span> <span class="what"></span>';
    body.querySelector('.who').textContent = a.title;
    body.querySelector('.what').textContent = '\u2014 ' + a.message;
    const x = document.createElement('button');
    x.textContent = '\u00d7';
    x.title = 'Dismiss';
    x.setAttribute('aria-label', 'Dismiss');
    x.onclick = async () => {
      el.remove();
      alertSig = '';   // let the next poll rebuild from whatever is left
      try {
        await fetch('/api/dismiss', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({key: a.key}),
        });
      } catch (e) { /* it is gone from the page either way */ }
    };
    el.appendChild(body);
    el.appendChild(x);
    box.appendChild(el);
  }
}

// Every row the user has pressed Resume on and the server has not yet
// reported as starting. The server puts a starting session
// at the top of the list, but it only knows one is starting once the POST has
// landed — and a poll can repaint in between, which would drop the row back
// where it was for a moment. Holding the id here lets the page promote it on
// the click itself, so the row moves under the finger rather than a beat later.
// Cleared as soon as the server's own answer says the same thing.
const promoted = new Set();

// ------------------------------------------------------------------ search --
//
// Every session the page can show is already in the page, so searching filters
// what has been fetched and asks the server nothing. That is also what lets the
// matching be loose: with a couple of dozen candidates in hand there is room to
// try several readings of what was typed and keep the best one.
//
// A name is matched four ways, in this order of confidence:
//
//   at a word start   "cont" in "session controller"
//   anywhere          "ntrol" in "session controller"
//   letters in order  "sesctl", "hlth" — dropped letters and initials, which
//                     is how a name half-remembered actually gets typed
//   one or two typos  "helth", "controler" — bounded edit distance per word
//
// Words are matched independently and in any order, so "notes garden" finds
// "garden notes"; every word has to match something or the session is out.
// Session ids match too, on plain substring, for a pasted id.

// Levenshtein, abandoned as soon as it is clear the answer exceeds `max`.
// Bounded because that is the only reason it is affordable to run per word.
function editDistance(a, b, max) {
  if (Math.abs(a.length - b.length) > max) return max + 1;
  let prev = Array.from({length: b.length + 1}, (_, i) => i);
  for (let i = 1; i <= a.length; i++) {
    const cur = [i];
    let best = i;
    for (let j = 1; j <= b.length; j++) {
      cur[j] = a[i - 1] === b[j - 1]
        ? prev[j - 1]
        : 1 + Math.min(prev[j - 1], prev[j], cur[j - 1]);
      if (cur[j] < best) best = cur[j];
    }
    if (best > max) return max + 1;
    prev = cur;
  }
  return prev[b.length];
}

// Where the letters of `word` appear in `hay`, in order, preferring matches
// that start a word and cluster together. Null if they are not all there.
function subsequence(word, hay) {
  const at = [];
  let i = 0;
  for (const ch of word) {
    const found = hay.indexOf(ch, i);
    if (found < 0) return null;
    at.push(found);
    i = found + 1;
  }
  let gaps = 0;
  for (let k = 1; k < at.length; k++) gaps += at[k] - at[k - 1] - 1;
  return {at, gaps};
}

const isWordStart = (hay, i) => i === 0 || /[\s_/.-]/.test(hay[i - 1]);

// One typed word against one name. {score, at:[indexes]} or null.
function matchWord(word, hay) {
  const direct = hay.indexOf(word);
  if (direct >= 0) {
    const at = [];
    for (let i = 0; i < word.length; i++) at.push(direct + i);
    return {score: (isWordStart(hay, direct) ? 1000 : 700) - direct, at};
  }
  const seq = subsequence(word, hay);
  if (seq) {
    return {score: Math.max(120, 500 - seq.gaps * 8 - seq.at[0] * 2), at: seq.at};
  }
  // Nothing lines up letter for letter, so this is either a typo or a miss.
  // Compared word by word rather than against the whole name: one wrong letter
  // in "health" is a typo, the same letter in a 40-character title is noise.
  const budget = word.length >= 5 ? 2 : 1;
  let best = null;
  const re = /[^\s_/.-]+/g;
  let m;
  while ((m = re.exec(hay))) {
    const d = editDistance(word, m[0], budget);
    if (d > budget) continue;
    const at = [];
    for (let i = 0; i < m[0].length; i++) at.push(m.index + i);
    const score = 300 - d * 90 - m.index;
    if (!best || score > best.score) best = {score, at};
  }
  return best;
}

// The whole query against one session. Null means it does not belong on screen.
function matchSession(words, s) {
  const title = (s.title || '').toLowerCase();
  const id = (s.session_id || '').toLowerCase();
  let score = 0;
  const at = new Set();
  for (const w of words) {
    const hit = matchWord(w, title);
    if (hit) {
      score += hit.score;
      for (const i of hit.at) at.add(i);
      continue;
    }
    // An id is pasted, not remembered, so it is matched exactly or not at all.
    if (id.includes(w)) { score += 200; continue; }
    return null;
  }
  // A name that is only the thing typed beats one that merely contains it.
  if (words.join(' ') === title) score += 500;
  return {score, ranges: ranges(Array.from(at).sort((a, b) => a - b))};
}

// Adjacent indexes collapsed into [start, end) spans, so the highlight is drawn
// as a few pieces of text rather than one element per letter.
function ranges(idx) {
  const out = [];
  for (const i of idx) {
    const last = out[out.length - 1];
    if (last && last[1] === i) last[1] = i + 1;
    else out.push([i, i + 1]);
  }
  return out;
}

// The typed words, or [] when the field is empty and everything is shown.
function query() {
  const raw = (document.getElementById('q').value || '').trim().toLowerCase();
  return raw ? raw.split(/\s+/) : [];
}

// Writes the name into the row, with the matched letters marked. Built out of
// text nodes rather than a string of HTML: a session title is arbitrary user
// text and still has no business being parsed as markup.
function paintTitle(el, title, spans) {
  el.textContent = '';
  let at = 0;
  for (const [from, to] of spans || []) {
    if (from > at) el.appendChild(document.createTextNode(title.slice(at, from)));
    const m = document.createElement('mark');
    m.textContent = title.slice(from, to);
    el.appendChild(m);
    at = to;
  }
  el.appendChild(document.createTextNode(title.slice(at)));
}

// Every row the user has pressed Stop (or Stop all) on. A stop is a SIGTERM and claude takes a
// moment over it — it flushes its transcript on the way out — so the poll that
// follows the press still sees the session live. Without this the button would
// spring back to "Stop" as though the press had not landed. Dropped as soon as
// the server agrees the session is gone.
const stopping = new Set();
// Sessions with a Resume or Stop request still on its way. Kept per session,
// so pressing a second card while the first is busy works too.
const pending = new Set();

// Move the promoted row to the front and show it as starting. Applied to
// whatever the page is about to draw, including a poll that overtook the POST.
function withPromoted(sessions) {
  if (!promoted.size) return sessions;
  const front = [], rest = [];
  for (const s of sessions) {
    if (!promoted.has(s.session_id)) { rest.push(s); continue; }
    if (s.live || s.starting) { promoted.delete(s.session_id); rest.push(s); continue; }
    front.push(Object.assign({}, s, {starting: true}));
  }
  for (const id of promoted)
    if (!sessions.some(s => s.session_id === id)) promoted.delete(id);
  return front.concat(rest);
}

// ── holding the order still ──────────────────────────────────────────────
// A press changes a session's state, and its state decides where its card
// sits — so without this the card you just pressed, or the one you were about
// to, slides away under your finger. While someone is touching the page (and
// for a few seconds after), every card keeps its place and only what it says
// changes; the list re-sorts once the hands have gone quiet, with the cards
// visibly sliding to their new places.
const HOLD_MS = 3000;
let lastTouch = 0;
let drawnOrder = [];      // session ids, in the order last put on screen
let reorderedAt = 0;      // when a card last changed place
let settleT = null;
function touched() {
  lastTouch = performance.now();
  clearTimeout(settleT);
  settleT = setTimeout(() => render(lastSessions), HOLD_MS + 50);
}
for (const ev of ['pointerdown', 'pointermove', 'wheel', 'touchstart',
                  'keydown', 'scroll'])
  addEventListener(ev, touched, {passive: true, capture: true});

function holding() {
  return busy || pending.size > 0 || performance.now() - lastTouch < HOLD_MS ||
    !!document.querySelector('dialog[open]');
}

// Keep every card that was already on screen where it was; anything new goes
// after them, in the order the server gave it.
function heldOrder(sessions) {
  if (!holding() || !drawnOrder.length) return sessions;
  const at = new Map(drawnOrder.map((id, i) => [id, i]));
  return sessions.map((s, i) => ({s, i}))
    .sort((a, b) => (at.has(a.s.session_id) ? at.get(a.s.session_id)
                                            : drawnOrder.length + a.i) -
                    (at.has(b.s.session_id) ? at.get(b.s.session_id)
                                            : drawnOrder.length + b.i))
    .map(x => x.s);
}

// A tap that lands on a button which only just moved under the finger was
// meant for whatever used to be there.
function justMoved() { return performance.now() - reorderedAt < 500; }

function render(sessions) {
  sessions = heldOrder(withPromoted(sessions));
  const order = sessions.map(s => s.session_id);
  if (drawnOrder.length && order.join() !== drawnOrder.join())
    reorderedAt = performance.now();
  drawnOrder = order;
  // Once the row is dead — or gone from the list entirely — the stop it was
  // waiting on has happened, and the button goes back to being a Resume.
  for (const id of stopping) {
    const s = sessions.find(x => x.session_id === id);
    if (!s || !s.live) stopping.delete(id);
  }

  // Searching happens after the two bookkeeping steps above and before
  // anything is drawn. After, because both of them ask questions about the
  // whole list — a promoted or stopping row filtered off screen has not
  // stopped starting or stopping, and reading a filtered list would have this
  // page decide it had.
  const words = query();
  const total = sessions.length;
  const hits = new Map();
  if (words.length) {
    const scored = [];
    sessions.forEach((s, i) => {
      const m = matchSession(words, s);
      // Position in the unfiltered list is the tie-break, so equally good
      // matches stay in the order the page would otherwise have shown them.
      if (m) scored.push({s, m, i});
    });
    scored.sort((a, b) => b.m.score - a.m.score || a.i - b.i);
    sessions = scored.map(x => { hits.set(x.s.session_id, x.m.ranges); return x.s; });
  }
  const count = document.getElementById('count');
  count.textContent = words.length ? sessions.length + ' of ' + total : '';
  // The × appears the moment there is something to clear. Keyed off the raw
  // field rather than the parsed words, because a field holding only spaces
  // filters nothing but is still not empty, and an × that will not go away is
  // worse than one that arrives a keystroke early.
  document.getElementById('clear').hidden =
    !document.getElementById('q').value;
  const empty = document.getElementById('empty');
  empty.textContent = words.length ? 'Nothing matches that.' : 'No sessions yet.';
  empty.hidden = sessions.length > 0;

  // Where each card is now, so the ones that change place can slide there
  // instead of jumping.
  const before = new Map();
  for (const el of list.children) before.set(el.dataset.id, el.getBoundingClientRect());

  list.innerHTML = '';
  for (const s of sessions) {
    const row = document.createElement('div');
    row.dataset.id = s.session_id;
    row.className = 'row' + (s.live ? ' on' : s.starting ? ' starting' : '') +
                    (s.error && !s.live && !s.starting ? ' bad' : '');
    // RSS only for live rows, and only in MB: when the container is full the
    // question is always "which of these do I stop", and that is the number
    // that answers it. The context reading is not repeated here — it is the
    // card's hero number.
    const facts = [ago(s.mtime),
                   s.live && s.status ? s.status : '',
                   s.live && s.rss_mb ? s.rss_mb + 'MB' : '']
      .filter(Boolean).join(' · ') +
      (s.error ? ' · <span class="err">' + esc(s.error) + '</span>' : '');
    const dot = s.live ? (s.status === 'busy' ? ' busy' : ' on')
                       : (s.starting ? ' starting' : '');
    row.innerHTML =
      '<span class="dot' + dot + '"></span>' +
      '<div class="meta"><div class="title"></div>' +
      ctxHero(s.ctx) + ctxGauge(s.ctx) +
      '<div class="facts">' + facts + '</div></div>';
    if (s.helper) {
      const tag = document.createElement('span');
      tag.className = 'tag';
      tag.textContent = 'helper';
      tag.title = 'A headless claude -p started by a hook, not a session. ' +
                  'It exits on its own; stopping it only aborts its task.';
      row.querySelector('.meta .title').after(tag);
    }
    paintTitle(row.querySelector('.title'), s.title, hits.get(s.session_id));

    const btn = document.createElement('button');
    if (s.starting) {
      btn.textContent = 'Starting…';
      btn.disabled = true;
    } else if (s.live && stopping.has(s.session_id)) {
      btn.textContent = 'Stopping…';
      btn.className = 'stop';
      btn.disabled = true;
    } else if (s.live) {
      btn.textContent = 'Stop';
      btn.className = 'stop';
      btn.onclick = () => { if (!justMoved()) act('stop', s); };
    } else {
      btn.textContent = 'Resume';
      btn.className = 'go';
      btn.onclick = () => { if (!justMoved()) act('resume', s); };
    }
    row.appendChild(btn);
    list.appendChild(row);
  }
  slideFrom(before);
}

function slideFrom(before) {
  if (!before.size || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  for (const el of list.children) {
    const was = before.get(el.dataset.id);
    if (!was) continue;
    const now = el.getBoundingClientRect();
    const dx = was.left - now.left, dy = was.top - now.top;
    if (Math.abs(dx) < 1 && Math.abs(dy) < 1) continue;
    el.animate([{transform: `translate(${dx}px,${dy}px)`}, {transform: 'none'}],
               {duration: 420, easing: 'cubic-bezier(.2,.8,.3,1)'});
  }
}

// Resolves true only if the user picked the confirming button. <dialog>
// reports 'cancel' for Esc and backdrop dismissal too, so both land on false
// without needing to be handled separately.
function confirmDialog(title, bodyHtml, okLabel, danger) {
  const dlg = document.getElementById('confirmdlg');
  document.getElementById('cfTitle').textContent = title;
  document.getElementById('cfBody').innerHTML = bodyHtml;
  const ok = document.getElementById('cfOk');
  ok.textContent = okLabel;
  ok.className = danger ? 'danger' : 'go';
  dlg.showModal();
  return new Promise(res => {
    dlg.addEventListener('close', () => res(dlg.returnValue === 'ok'), {once: true});
  });
}

async function askNew() {
  const dlg = document.getElementById('newdlg');
  const input = document.getElementById('newname');
  input.value = '';
  dlg.showModal();
  input.focus();
  const ok = await new Promise(res => {
    dlg.addEventListener('close', () => res(dlg.returnValue === 'ok'), {once: true});
  });
  if (!ok) return;
  const name = input.value.trim();
  if (!name) { toast('A new session needs a name.', true); return; }
  busy = true;
  try {
    const r = await fetch('/api/new', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({title: name}),
    });
    const j = await r.json();
    toast(j.message || (j.ok ? 'Done.' : 'Failed.'), !j.ok);
  } catch (e) {
    toast('Request failed: ' + e, true);
  } finally {
    busy = false;
    refresh();
  }
}
document.getElementById('new').onclick = askNew;
// Enter in the name field means Start. Left to the form, it presses the first
// button in it — Cancel — so typing a name and hitting Enter threw it away.
document.getElementById('newname').onkeydown = e => {
  if (e.key !== 'Enter' || e.isComposing) return;
  e.preventDefault();
  document.getElementById('newdlg').close('ok');
};

async function stopAll() {
  if (busy) return;
  const live = lastSessions.filter(s => s.live);
  if (!live.length) return;
  const names = live.map(s => '<strong>' + esc(s.title) + '</strong>').join(', ');
  const okd = await confirmDialog(
    'Stop all ' + live.length + ' session' + (live.length === 1 ? '' : 's') + '?',
    'Stops ' + names + '. Their history is kept, so each can be resumed later '
      + '— but anything they are doing right now stops.',
    'Stop all', true);
  if (!okd) return;
  // Every card says what the press did straight away, as a single Stop does.
  live.forEach(s => stopping.add(s.session_id));
  clearTimeout(window._stopAllT);
  window._stopAllT = setTimeout(() => { stopping.clear(); refresh(); }, 120000);
  render(lastSessions);
  busy = true;
  try {
    const r = await fetch('/api/stop-all', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: '{}',
    });
    const j = await r.json();
    if (!j.ok) stopping.clear();
    toast(j.message || (j.ok ? 'Stopping…' : 'Failed.'), !j.ok);
  } catch (e) {
    stopping.clear();
    toast('Request failed: ' + e, true);
  } finally {
    busy = false;
    refresh();
  }
}
document.getElementById('stopall').onclick = stopAll;

// Redrawn from what the page already has, so the list narrows on the keystroke
// rather than on the next poll.
document.getElementById('q').oninput = () => render(lastSessions);
// Esc clears the field before it gives up focus, which is the order someone
// pressing it wants: the first press puts the whole list back.
document.getElementById('q').onkeydown = e => {
  if (e.key !== 'Escape') return;
  if (e.target.value) { e.target.value = ''; render(lastSessions); }
  else e.target.blur();
  e.stopPropagation();
};
// The × does what Esc does, for the hands that are not on a keyboard: there is
// no Esc key on a phone, and clearing a search by selecting the text and
// deleting it is three deliberate gestures for one intention. The cursor stays
// in the field afterwards, so the next thing typed goes where it is expected.
document.getElementById('clear').onclick = () => {
  const q = document.getElementById('q');
  q.value = '';
  render(lastSessions);
  q.focus();
};
// "/" is the search key everywhere else; it must not be when the keystroke is
// part of what someone is writing.
addEventListener('keydown', e => {
  if (e.key !== '/' || e.metaKey || e.ctrlKey || e.altKey) return;
  const el = document.activeElement;
  if (el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' ||
             el.isContentEditable)) return;
  if (document.querySelector('dialog[open]')) return;
  e.preventDefault();
  document.getElementById('q').focus();
});

async function act(what, s) {
  const id = s.session_id;
  if (pending.has(id) || promoted.has(id) || stopping.has(id)) return;
  // Stopping is the one action that destroys something: the session goes away
  // and whatever it was in the middle of goes with it.
  if (what === 'stop') {
    const okd = await confirmDialog(
      'Stop this session?',
      'Stops <strong>' + esc(s.title) + '</strong>. Its history is kept, so you '
        + 'can resume it later — but anything it is doing right now stops.',
      'Stop', true);
    if (!okd) return;
  }
  // Promote before the request, not after it: the whole point is that the row
  // moves the instant it is pressed. If the server refuses, the next paint
  // puts it back where it was, which is the right answer for a resume that
  // never happened.
  if (what === 'resume') {
    promoted.add(id);
    // A pin that outlives its request would strand the row at the top saying
    // "Starting…" forever. Nothing normally reaches this — the server reports
    // the session as starting long before then — it is here for the request
    // that dies in a way the catch below never sees.
    setTimeout(() => { promoted.delete(id); refresh(); }, 120000);
    render(lastSessions);
  } else {
    // Same idea on the other side: the button says what the press did, from
    // the press rather than from the poll that comes after it. The matching
    // safety net, for the request that never comes back at all.
    stopping.add(id);
    setTimeout(() => { stopping.delete(id); refresh(); }, 120000);
    render(lastSessions);
  }
  pending.add(id);
  const undo = () => (what === 'resume' ? promoted : stopping).delete(id);
  try {
    const r = await fetch('/api/' + what, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({session_id: s.session_id, title: s.title}),
    });
    const j = await r.json();
    if (!j.ok) undo();
    // Neither of these needs announcing: the card the press landed on says it
    // itself, reading "Starting…" at the top of the list or going grey with a
    // Resume button. A toast on top of that is a second thing to read for news
    // the eye is already on. Only failures speak up, because nothing else on
    // screen would say so.
    if (!j.ok) toast(j.message || 'Failed.', true);
  } catch (e) {
    undo();
    toast('Request failed: ' + e, true);
  } finally {
    pending.delete(id);
    refresh();
  }
}

async function refresh() {
  try {
    const r = await fetch('/api/sessions', {cache: 'no-store'});
    if (r.status === 401) { location.reload(); return; }
    const j = await r.json();
    lastSessions = j.sessions || [];
    render(lastSessions);
    // Container headroom, not host free memory: the container's cap is what
    // actually refuses (and used to silently OOM-kill) a resume.
    const room = j.headroom_mb != null ? j.headroom_mb : j.available_mb;
    document.getElementById('sub').title =
      'Space a new session can take inside the workspace container, counting ' +
      'page cache the kernel will drop on demand.';
    const nLive = (j.sessions || []).filter(s => s.live).length;
    document.getElementById('stopall').hidden = !nLive;
    document.getElementById('sub').textContent =
      nLive + ' live' +
      (room != null ? ' · ' + room + 'MB room' : '');
    markStale(j.version);
    renderAlerts(j.alerts || []);
  } catch (e) { /* a poll that fails is not worth interrupting anyone over */ }
}

// Poll while the tab is visible. A backgrounded phone tab polling every few
// seconds is how a control page quietly becomes a battery complaint.
// The drifting light behind the cards stops with it, for the same reason: a
// 48-second animation nobody is looking at is still compositing every frame.
function schedule() {
  clearInterval(timer);
  document.getElementById('field').classList.toggle('rest', document.hidden);
  if (!document.hidden) { refresh(); timer = setInterval(refresh, 5000); }
}
document.addEventListener('visibilitychange', schedule);
schedule();
</script>
"""


# ----------------------------------------------------------------- handler --

class Handler(BaseHTTPRequestHandler):
    server_version = 'session-controller'
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):     # keep the journal for real events
        pass

    # -- helpers ------------------------------------------------------------
    def _authed(self):
        for part in self.headers.get('Cookie', '').split(';'):
            k, _, v = part.strip().partition('=')
            if k == COOKIE_NAME:
                return cookie_valid(v)
        return False

    def _proxied(self):
        """Whether this arrived through Caddy rather than straight at the port.

        The deployer probes the loopback port directly with no forwarded
        headers; that probe must not be answered with a login redirect, or a
        healthy service reads as down. Anything from a browser comes via the
        proxy and is authenticated normally.
        """
        return bool(self.headers.get('X-Forwarded-For')
                    or self.headers.get('X-Forwarded-Proto'))

    def _send(self, code, body, ctype='application/json', extra=None):
        raw = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        for k, v in (extra or {}):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj))

    def _needs_auth(self):
        """True (and the response is already sent) if this request may not proceed."""
        if not self._proxied() or self._authed():
            return False
        proto = self.headers.get('X-Forwarded-Proto', 'https')
        host = self.headers.get('X-Forwarded-Host') or self.headers.get(
            'Host', 'session.example.test')
        here = f'{proto}://{host}{self.path}'
        if self.path.startswith('/api/'):
            self._json(401, {'ok': False, 'error': 'not signed in'})
        else:
            self.send_response(302)
            self.send_header('Location', AUTH_URL + '?next=' + quote(here, safe=''))
            self.send_header('Content-Length', '0')
            self.end_headers()
        return True

    def _body(self):
        try:
            n = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            return {}
        if n <= 0 or n > 64_000:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode())
        except (ValueError, OSError):
            return {}

    # -- routes -------------------------------------------------------------
    def do_GET(self):
        path = urlparse(self.path).path
        if path in ('/healthz', '/api/version'):
            return self._send(200, VERSION, 'text/plain')
        # /version.json is the fleet-wide contract the shared version chip
        # fetches on every service. Unauthenticated for the same reason the
        # icon is: it is one string, and the chip has to work before login.
        if path == '/version.json':
            return self._send(200, json.dumps({'version': VERSION}),
                              'application/json')
        # The icon is exempt: a browser fetches it before anything else, and
        # answering that with a login redirect just leaves the tab blank-faced.
        # There is nothing in it worth an auth check.
        if path == '/favicon.svg':
            return self._send(200, FAVICON, 'image/svg+xml')
        # Same for the home-screen app's manifest and icons: a phone fetches them without the
        # login cookie when the page is added to its home screen.
        if path in ICON_PNGS:
            return self._send(200, ICON_PNGS[path], 'image/png')
        if path == '/manifest.json':
            return self._send(200, MANIFEST, 'application/manifest+json')
        if self._needs_auth():
            return
        if path == '/':
            return self._send(200, PAGE, 'text/html; charset=utf-8')
        if path == '/api/sessions':
            try:
                sessions = list_sessions_cached()
            except Exception as e:
                log(f'/api/sessions failed: {e!r}')
                return self._json(500, {'ok': False, 'error': str(e)})
            return self._json(200, {
                'ok': True,
                'version': VERSION,
                'sessions': sessions,
                'available_mb': available_mem_mb(),
                'headroom_mb': container_headroom_mb(droppable=True),
                'alerts': alerts(),
            })
        return self._send(404, 'not found', 'text/plain')

    def do_POST(self):
        path = urlparse(self.path).path
        if self._needs_auth():
            return
        body = self._body()
        session_id = (body.get('session_id') or '').strip()
        if path == '/api/dismiss':
            ok, message = dismiss((body.get('key') or '').strip())
        elif path == '/api/new':
            ok, message = new_session(body.get('title') or '')
        elif path == '/api/resume':
            ok, message = resume(session_id, (body.get('title') or '').strip())
        elif path == '/api/stop':
            ok, message = stop(session_id)
        elif path == '/api/stop-all':
            ok, message = stop_all()
        else:
            return self._send(404, 'not found', 'text/plain')
        return self._json(200 if ok else 409, {'ok': ok, 'message': message})


class Server(ThreadingHTTPServer):
    # Python defaults this to 5, which is not enough here and silently loses
    # requests when it is exceeded: the kernel drops the SYN, curl reports no
    # response at all, and the handler never runs — so there is nothing in the
    # log to suggest the request ever existed. Seen as a resume
    # that produced an empty reply and no 'resuming' line, alongside a rising count of
    # TcpExtListenDrops. A request that takes a second or two of `docker exec`
    # is normal here, and the page polls, so a handful of connections in flight
    # is the ordinary case rather than an overload.
    request_queue_size = 128
    daemon_threads = True

    def handle_error(self, request, client_address):
        """Swallow the noise of a client that went away mid-request.

        A phone that locks its screen, or a page navigated away from during a
        poll, resets the connection — which the default handler reports as a
        twenty-line traceback in the journal. There is nothing to act on, and it
        buried the lines that do matter under thousands of these. Anything that
        is not a hung-up peer still gets its traceback.
        """
        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def main():
    log(f'session-controller {VERSION} listening on :{PORT}')
    _load_alerts()
    Server(('127.0.0.1', PORT), Handler).serve_forever()


if __name__ == '__main__':
    main()
