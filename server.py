#!/usr/bin/env python3
"""session-controller — resume and stop Claude Code sessions from a phone.

Served at session.<your domain>. Runs on the host (not in the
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
Never shows a login form, never checks a password and holds no signing key: it
asks the sign-in service (AUTH_ME_URL) who the shared `osmosis_sso` cookie belongs
to and bounces anyone else to the central login at auth.<your domain> with ?next
back here. One read
skips that: vps-health's session-name lookup, straight at the loopback port with
no forwarded headers and its own X-Session-Names header, gets each session's
name and ids only. The deployer's health check asks /healthz, which is public.

Every route is listed in ROUTES as public or as needing `session:control`, and
one check before any route enforces it; an unlisted route is a 404. The owner
holds every privilege; anyone else signed in holds the privileges the sign-in
service lists and, without the one needed, gets a "no access" page with a
sign-out button instead of the login page.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse
import urllib.request
import base64
import calendar
import collections
import html
import http.client
import shlex
import email.utils
import hashlib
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
# The Coder workspace container the sessions run in (required), and its user's home folder there.
CONTAINER = os.environ.get('CONTAINER', '')
HOME_DIR = os.environ.get('CONTAINER_HOME', '/home/coder')
CLAUDE_DIR = HOME_DIR + '/.claude'
# Your site's domain (BASE_DOMAIN, required): this page is session.<domain>, the sign-in auth.<domain>.
BASE_DOMAIN = os.environ.get('BASE_DOMAIN', '')
PROJECT_DIR = CLAUDE_DIR + '/projects/' + HOME_DIR.replace('/', '-')
# claude writes one JSON file per running process here, <pid>.json, and removes
# it on exit. It carries the session id, the /rename title, the live idle/busy
# status and the current bridgeSessionId. Contrary to an earlier reading of it,
# `--remote-control` resumes DO register here — verified on a resumed
# session, which wrote a full entry including its bridgeSessionId.
SESSIONS_DIR = CLAUDE_DIR + '/sessions'
# An optional claims board: one JSON file per session, {session, task, status, waiting}. A session
# about to end its turn to wait on something other than the person (another session, a deploy)
# writes a "waiting" entry there, and the page shows it On hold instead of Idle. No folder, no On hold.
CLAIMS_DIR = os.environ.get('CLAIMS_DIR', CLAUDE_DIR + '/shared/claims')
# Where the pty launcher leaves its account of how a launch ended. Inside the
# container, because that is the only filesystem both sides can see.
LAUNCH_LOG_DIR = CLAUDE_DIR + '/session-controller'
LOG_FILE = os.environ.get('LOG_FILE', '/opt/session-controller/server.log')
# The login form is served from auth's ROOT, not /login: that path exists but
# only accepts the POST the form submits, so sending a browser there returns a
# bare 405 error page instead of a login. Every other service on the fleet
# redirects to the root, and so must this one.
AUTH_URL = os.environ.get('AUTH_URL', f'https://auth.{BASE_DOMAIN}/')

# Launching another claude on a server whose memory is already tight produces a slow,
# confusing timeout rather than an error. Refuse early instead. These numbers came from
# watching real launches fail; set them to suit yours.
MIN_AVAILABLE_MB = int(os.environ.get('MIN_AVAILABLE_MB', '500'))
# A resumed session settles around 380-400MB RSS and spikes above that while it
# replays the transcript. With the container memory-capped, this is the number that
# decides whether a resume lives or gets OOM-killed — keep it above what a whole
# session costs, not just above the steady state.
MIN_CONTAINER_HEADROOM_MB = int(os.environ.get('MIN_CONTAINER_HEADROOM_MB', '600'))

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

def docker_exec(*args, timeout=20, input=None):
    """A timeout here is an expected event, not an error: every call competes
    with whatever claude is booting on a small server. Report it as a failed
    result and let callers — all of which poll — try again."""
    try:
        return subprocess.run(
            ['docker', 'exec', '-u', 'coder', *(['-i'] if input is not None else []),
             CONTAINER, *args],
            input=input, capture_output=True, text=True, timeout=timeout,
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
    os.chdir(os.environ.get('HOME', '/home/coder'))     # launching from elsewhere trips "workspace not trusted"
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

    Every launch passes these explicitly (a resume can keep a model or effort
    picked by hand instead, see pick_model). Without them a switch of the fleet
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
    effort = plan_effort() or effort
    return (model if isinstance(model, str) and model else None,
            effort if isinstance(effort, str) and effort else None)


# The efforts plan_effort() and settings.json hand out. A session on any other
# effort (low, xhigh, max) was set that way by hand.
PIN_EFFORTS = ('medium', 'high')


def model_family(model):
    """'claude-opus-5-5' -> 'opus'; None for anything that is not a model id."""
    m = re.match(r'claude-([a-z]+)', model or '')
    return m.group(1) if m else None


def pick_model(pin, last, picked=(None, None)):
    """The model and effort a resumed session should launch with.

    `pin` is the fleet's (model, effort), `last` the (model, effort) of the
    session's last real turn, `picked` the (model, effort) the user last
    switched this session to by hand (read_picks). Passing the pin alone took
    away a model the user had picked for that one session: a session switched
    to Fable came back on Opus after every restart.

    A hand-picked model wins; failing that, the last turn's. Either one in the
    pin's family (Opus) just means "the fleet default" and moves to the pin, so
    a fleet switch still reaches it; another family (Fable, Sonnet, Haiku)
    stays. A hand-picked effort always stays. Otherwise the last turn's effort
    stays when it is one the pin never hands out (low, xhigh, max), or when the
    session is staying off the pin's model; else the pin's.
    """
    pin_model, pin_effort = pin
    last_model, last_effort = last
    picked_model, picked_effort = picked
    model = pin_model
    want = picked_model or last_model
    if want and model_family(want) and model_family(want) != model_family(pin_model):
        model = want
    if picked_effort:
        return model, picked_effort
    if last_effort and (last_effort not in PIN_EFFORTS or model != pin_model):
        return model, last_effort
    return model, pin_effort


def session_model(session_id):
    """(model, effort) of the session's last real turn, read like the card's
    chip (CTX_AWK over the transcript's tail); (None, None) if unknown.

    An effort the session set for itself counts as unknown: a session can start
    a skill named effort-<level>, which holds until its turn ends. Kept across a
    restart, that level would have stayed for good. The whole transcript is
    searched for it, because a long turn pushes it out of the tail.
    """
    if not SESSION_ID_RE.match(session_id or ''):
        return None, None
    path = shlex.quote(f'{PROJECT_DIR}/{session_id}.jsonl')
    r = docker_exec('sh', '-c', f"tail -c {CTX_TAIL_BYTES} {path} 2>/dev/null | awk '{CTX_AWK}'; "
                    f"grep -ao '\"skill\":\"effort-[a-z]*\"' {path} 2>/dev/null | tail -n 1", timeout=30)
    lines = r.stdout.splitlines() if r.returncode == 0 else []
    model, effort = parse_model_lines(lines)
    if effort and f'"skill":"effort-{effort}"' in lines:
        effort = None
    return model, effort


def parse_model_lines(lines):
    """CTX_AWK's MODEL and EFFORT lines -> (model, effort)."""
    got = {'MODEL': None, 'EFFORT': None}
    for line in lines:
        kind, _, val = line.partition(' ')
        if kind in got and val:
            got[kind] = val.strip()
    return got['MODEL'], got['EFFORT']


# The model and effort each session was last switched to by hand, kept here
# because launch() deletes the debug log a pick is written in. Keyed by session
# id and by 'title:<name>', so a session forked to a new id keeps its pick.
MODEL_PICKS_PATH = CLAUDE_DIR + '/state/model-picks.json'
PICK_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
PICK_MODEL_RE = re.compile(r'^claude-[a-z0-9.-]{1,60}$')

# Prints "<time> MODEL <id>" and "<time> EFFORT <level>" for every hand pick in
# the debug logs named after $1 (the session id). A pick from the app or a typed
# /model shows as `[engine] send set_model`, but so does the launch's own
# --model, always the first one in a log, so that one is skipped. An effort is
# only ever "applied" by a pick. A new-<title> log counts only when its launch
# record names this session: that is where a session started from the page
# wrote its picks until its first resume.
PICKS_SH = r'''
id=$1; shift
for f in "$@"; do
  case $f in */new-*) grep -qsF -- "$id" "${f%.debug*}.log" || continue ;; esac
  [ -f "$f" ] || continue
  awk '/\[engine\] send set_model model=/ { if (n++) { t = $1; sub(/.*model=/, ""); print t, "MODEL", $1 } }
       /apply_flag_settings applied effort=/ { t = $1; sub(/.*effort=/, ""); print t, "EFFORT", $1 }' "$f"
done
'''


def parse_picks(lines):
    """PICKS_SH output -> {'model': [time, id], 'effort': [time, level]}, the
    newest of each; a kind with no valid pick is left out."""
    out = {}
    for line in lines:
        parts = line.split()
        if len(parts) != 3:
            continue
        t, kind, val = parts
        ok = (kind == 'MODEL' and PICK_MODEL_RE.match(val)) or \
             (kind == 'EFFORT' and val in PICK_EFFORTS)
        key = kind.lower()
        if ok and (key not in out or t >= out[key][0]):
            out[key] = [t, val]
    return out


def read_picks(session_id, title):
    """Remember the picks in this session's debug logs and return the newest
    (model, effort) picked for it by hand, (None, None) where there is none."""
    files = [f'{LAUNCH_LOG_DIR}/{session_id}.debug', f'{LAUNCH_LOG_DIR}/{session_id}.debug.1']
    if title:
        k = launch_key('', title)
        files += [f'{LAUNCH_LOG_DIR}/{k}.debug', f'{LAUNCH_LOG_DIR}/{k}.debug.1']
    r = docker_exec('sh', '-c', PICKS_SH, 'sh', session_id, *files, timeout=30)
    found = parse_picks(r.stdout.splitlines() if r.returncode == 0 else [])
    store = _read_json(MODEL_PICKS_PATH)
    keys = [session_id] + ([f'title:{title}'] if title else [])
    rec = {}
    for src in [found] + [store.get(k) for k in keys]:
        for kind in ('model', 'effort'):
            v = (src or {}).get(kind) if isinstance(src, dict) else None
            if isinstance(v, list) and len(v) == 2 and (kind not in rec or v[0] > rec[kind][0]):
                rec[kind] = v
    if rec and any(store.get(k) != rec for k in keys):
        for k in keys:
            store[k] = rec
        body = json.dumps(store, indent=1, sort_keys=True)
        docker_exec('sh', '-c', 'mkdir -p "$(dirname "$1")" && cat > "$1.$$" && mv "$1.$$" "$1"',
                    'sh', MODEL_PICKS_PATH, input=body, timeout=15)
    return (rec.get('model') or [None, None])[1], (rec.get('effort') or [None, None])[1]


def launch_model(session_id, title=''):
    """The --model and --effort for a launch: the fleet pin for a new
    session, pick_model() for a resume. Called before launch() deletes the
    session's debug log, so a pick written there is saved first."""
    pin = fleet_pin()
    if not SESSION_ID_RE.match(session_id or ''):
        return pin
    try:
        picked = read_picks(session_id, title)
    except Exception as e:      # unreadable logs must not stop the launch
        log(f'launch_model: could not read the picks ({type(e).__name__})')
        picked = (None, None)
    try:
        last = session_model(session_id)
    except Exception as e:      # an unreadable transcript must not stop the launch
        log(f'launch_model: could not read the last model ({type(e).__name__}); using the pin')
        last = (None, None)
    return pick_model(pin, last, picked)


def plan_effort():
    """Effort for the plan the account is on: high on Max, medium on Pro.

    Max has the room for high effort on every session; Pro runs out of quota
    too fast for it. The plan is asked of Anthropic on every launch: the copy
    in the saved login is only written at sign-in, so it goes stale when the
    account changes plan. That saved copy is the fallback when the
    live answer can't be had. None when neither can be read, which leaves
    settings.json's effortLevel in charge.
    """
    r = docker_exec('cat', CLAUDE_DIR + '/.credentials.json', timeout=15)
    try:
        oauth = json.loads(r.stdout)['claudeAiOauth']
    except (ValueError, KeyError, TypeError):
        return None
    try:
        req = urllib.request.Request(
            'https://api.anthropic.com/api/oauth/profile',
            headers={'Authorization': 'Bearer ' + oauth['accessToken'],
                     'anthropic-beta': 'oauth-2025-04-20'})
        with urllib.request.urlopen(req, timeout=5) as resp:
            account = json.load(resp).get('account') or {}
        if isinstance(account.get('has_claude_max'), bool):
            return 'high' if account['has_claude_max'] else 'medium'
    except Exception as e:
        log(f'plan_effort: live plan unavailable ({type(e).__name__}); using the saved one')
    plan = oauth.get('subscriptionType')
    if not isinstance(plan, str):
        return None
    return 'high' if 'max' in plan.lower() else 'medium'


# ------------------------------------------------------------------ sign-in --
#
# Claude's sign-in has a fixed life of about 30 days (refreshTokenExpiresAt in
# the credentials file), and renewing the hourly token does not extend it. When
# it ends every session and scheduled Claude job fails with "OAuth session
# expired and could not be refreshed" until someone signs in again.
# Signing in used to mean opening a Coder workspace; this page now
# does it itself: `claude auth login` prints a link, the user opens it, and the
# code that page shows is pasted back here and handed to the waiting command.
# A notification warns three days ahead, and again if it has ended (_signin_watch_loop).
#
# The end date is the one Claude saves, but a sign-in that arrives without one
# keeps the old date. So once
# the date has passed this asks Claude itself, with a one-word request to the
# smallest model, before it says signed out.
#
# Only times ever leave this server: the tokens stay in the container's file.

CREDENTIALS = CLAUDE_DIR + '/.credentials.json'
SIGNIN_WARN_AHEAD = 3 * 86400   # the card shows from this long before the end
SIGNIN_TTL = 600                # a started sign-in is dropped after ten minutes
SIGNIN_LINK = re.compile(rb'(https://\S+/oauth/authorize\?\S+)\s')
SIGNIN_CODE = re.compile(r'[A-Za-z0-9#_.~\-]{8,512}')

_SIGNIN_LOCK = threading.Lock()
_signin = {'proc': None, 'buf': b'', 'url': None, 'started': 0.0, 'ends_before': None}
# sure: False while 'out' only rests on the saved date and Claude could not be asked.
_signin_cache = {'at': 0.0, 'value': None, 'sure': True}
SIGNIN_RECHECK_OK = 3600        # a check that worked is believed for an hour
SIGNIN_RECHECK_OUT = 600        # one that failed is tried again after ten minutes
SIGNIN_REFUSED = re.compile(r'OAuth session expired|Failed to authenticate|'
                            r'Not logged in|Please run /login|Invalid API key', re.I)
_signin_live = {'at': 0.0, 'marker': None, 'works': None}


def _signin_read_ends():
    """(signed_in, ends, marker) from the credentials file; None when it can't
    be read. marker is the hourly token's end, which moves whenever the sign-in
    is renewed or replaced, so a past check is known to be out of date."""
    r = docker_exec('cat', CREDENTIALS, timeout=15)
    try:
        oauth = json.loads(r.stdout)['claudeAiOauth']
    except (ValueError, KeyError, TypeError):
        return None
    try:
        ends = float(oauth.get('refreshTokenExpiresAt') or 0) / 1000
    except (TypeError, ValueError):
        ends = 0.0
    return bool(oauth.get('accessToken')), ends, oauth.get('expiresAt')


def _signin_check_argv():
    """A one-word request to the smallest model, run the way sessions run.
    It leaves no session behind, loads no tools, and renews the hourly token
    through Claude's own locked renewal if that is due."""
    return ['docker', 'exec', '-u', 'coder', '-w', '/tmp',
            '-e', f'HOME={HOME_DIR}', '-e', 'DISABLE_AUTOUPDATER=1',
            CONTAINER, claude_binary(), '-p', 'OK', '--model', 'haiku',
            '--no-session-persistence', '--tools', '', '--strict-mcp-config',
            '--setting-sources', 'user']


def _signin_works(marker):
    """Whether Claude still works past the saved end date: True, False, or None
    when the check itself failed (timeout, network, usage limit) and says
    nothing either way. Rechecked hourly, sooner after a failure, and at once
    when the sign-in changed."""
    now = time.time()
    with _SIGNIN_LOCK:
        last = dict(_signin_live)
    wait = SIGNIN_RECHECK_OK if last['works'] else SIGNIN_RECHECK_OUT
    if last['works'] is not None and last['marker'] == marker and now - last['at'] < wait:
        return last['works']
    try:
        r = subprocess.run(_signin_check_argv(), capture_output=True, text=True, timeout=90)
        out = (r.stdout or '') + (r.stderr or '')
        works = True if r.returncode == 0 else (False if SIGNIN_REFUSED.search(out) else None)
    except (subprocess.TimeoutExpired, OSError):
        works = None
    if works is None:
        return last['works']
    if works != last['works']:
        log(f'sign-in: past its saved end, Claude {"still works" if works else "is signed out"}')
    with _SIGNIN_LOCK:
        _signin_live.update(at=now, marker=marker, works=works)
    return works


def _signin_refresh():
    """Read the sign-in and keep the answer. None when the file can't be read."""
    read = _signin_read_ends()
    if read is None:
        return None
    signed_in, ends, *rest = read
    now = time.time()
    sure = True
    if not signed_in:
        state = 'out'
    elif ends and now >= ends:
        # The date says it has ended; Claude has the last word.
        works = _signin_works(rest[0] if rest else None)
        state = 'ok' if works else 'out'
        sure = works is not None
    elif ends and ends - now <= SIGNIN_WARN_AHEAD:
        state = 'soon'
    else:
        state = 'ok'
    value = {'state': state, 'ends': int(ends) or None}
    with _SIGNIN_LOCK:
        _signin_cache.update(at=now, value=value, sure=sure)
    return value


def signin_status(fresh=False):
    """How Claude's sign-in stands, for the page: {'state', 'ends'}.

    state is 'out' (no sign-in, or it has ended), 'soon' (ends within
    SIGNIN_WARN_AHEAD) or 'ok'. The page polls every few seconds and the answer
    changes about once a month, so a poll gets the last answer and, once that
    is a minute old, starts a re-read in the background: a busy container must
    never hold up the session list. None until the first read lands.
    """
    if fresh:
        return _signin_refresh()
    with _SIGNIN_LOCK:
        value = _signin_cache['value']
        stale = time.time() - _signin_cache['at'] >= 60
        if stale and not _signin_cache.get('reading'):
            _signin_cache['reading'] = True
        else:
            stale = False
    if stale:
        def read():
            try:
                _signin_refresh()
            finally:
                with _SIGNIN_LOCK:
                    _signin_cache['reading'] = False
        threading.Thread(target=read, daemon=True).start()
    return value


def _signin_argv():
    """The sign-in command, run as the user every session runs as."""
    return ['docker', 'exec', '-i', '-u', 'coder',
            '-e', f'HOME={HOME_DIR}', '-e', 'BROWSER=/bin/false',
            '-e', 'DISABLE_AUTOUPDATER=1',
            CONTAINER, claude_binary(), 'auth', 'login']


def _signin_drop_locked():
    p = _signin['proc']
    _signin.update(proc=None, buf=b'', url=None)
    if p and p.poll() is None:
        try:
            p.kill()
        except OSError:
            pass


def _signin_pump(p):
    """Collect the command's output; it prints its prompt without a newline."""
    fd = p.stdout.fileno()
    while True:
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        with _SIGNIN_LOCK:
            if _signin['proc'] is not p:
                continue
            _signin['buf'] += chunk
            if not _signin['url']:
                m = SIGNIN_LINK.search(_signin['buf'])
                if m:
                    _signin['url'] = m.group(1).decode()


def _signin_expire(p):
    with _SIGNIN_LOCK:
        if _signin['proc'] is p:
            _signin_drop_locked()
            log('sign-in: dropped one left unfinished for ten minutes')


def signin_start():
    """Start `claude auth login` and return (ok, the link to open or why not)."""
    now = time.time()
    with _SIGNIN_LOCK:
        p = _signin['proc']
        if p and p.poll() is None and _signin['url'] and now - _signin['started'] < SIGNIN_TTL:
            return True, _signin['url']
        _signin_drop_locked()
    before = _signin_read_ends()
    with _SIGNIN_LOCK:
        _signin_drop_locked()
        try:
            p = subprocess.Popen(_signin_argv(), stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except OSError as e:
            log(f'sign-in: could not start: {e!r}')
            return False, 'Could not start the sign-in.'
        _signin.update(proc=p, buf=b'', url=None, started=now,
                       ends_before=before[1] if before else None)
    threading.Thread(target=_signin_pump, args=(p,), daemon=True).start()
    t = threading.Timer(SIGNIN_TTL, _signin_expire, args=(p,))
    t.daemon = True
    t.start()
    deadline = time.time() + 25
    while time.time() < deadline:
        with _SIGNIN_LOCK:
            if _signin['proc'] is not p:
                return False, 'The sign-in was replaced by a newer one.'
            if _signin['url']:
                log('sign-in: link ready')
                return True, _signin['url']
        if p.poll() is not None:
            break
        time.sleep(0.2)
    with _SIGNIN_LOCK:
        tail = _signin['buf'].decode(errors='replace').strip().splitlines()[-1:] if _signin['proc'] is p else []
        if _signin['proc'] is p:
            _signin_drop_locked()
    log(f'sign-in: no link offered ({tail[0][:120] if tail else "no output"})')
    return False, 'Claude did not offer a sign-in link. Try again in a minute.'


def signin_finish(code):
    """Hand the pasted code to the waiting sign-in: (ok, what to tell the user)."""
    code = (code or '').strip()
    if not SIGNIN_CODE.fullmatch(code):
        return False, "That doesn't look like a sign-in code. Copy the whole code from the sign-in page."
    with _SIGNIN_LOCK:
        p = _signin['proc']
        if not p or p.poll() is not None:
            _signin_drop_locked()
            return False, 'This sign-in has expired. Press Sign in to start again.'
        mark = len(_signin['buf'])
        before = _signin['ends_before']
    try:
        p.stdin.write(code.encode() + b'\n')
        p.stdin.flush()
    except OSError:
        pass
    try:
        p.wait(timeout=45)
    except subprocess.TimeoutExpired:
        pass
    time.sleep(0.3)   # let the reader take the last words
    with _SIGNIN_LOCK:
        out = _signin['buf'][mark:].decode(errors='replace') if _signin['proc'] is p else ''
        rc = p.poll()
        if _signin['proc'] is p:
            _signin_drop_locked()
    status = signin_status(fresh=True)
    # Believe the file over the exit code: a command that stopped to ask
    # something else after a good code has still written the new sign-in.
    renewed = bool(status and status['state'] != 'out' and status['ends']
                   and status['ends'] != int(before or 0))
    if rc == 0 or renewed:
        log('sign-in: signed in')
        return True, 'Signed in.'
    lines = [l.strip() for l in out.splitlines() if l.strip()]
    why = lines[-1] if lines else ''
    why = re.sub(r'^(Login failed:|Error:)\s*', '', why)
    log(f'sign-in: refused ({why[:120] or "no output"})')
    return False, why[:300] or 'The sign-in did not go through. Press Sign in to try again.'


_retention = {'at': 0.0, 'text': None}


def retention_text():
    """How long Claude keeps an idle session's history, in words ("1 year").

    From `cleanupPeriodDays` in settings.json (Claude's default is 30 when it
    is unset). Read at most every five minutes: the page polls every few
    seconds and this almost never changes.
    """
    now = time.time()
    if now - _retention['at'] < 300:
        return _retention['text']
    r = docker_exec('cat', '/home/coder/.claude/settings.json', timeout=15)
    try:
        days = (json.loads(r.stdout) if r.returncode == 0 else {}).get('cleanupPeriodDays', 30)
    except ValueError:
        days = None
    if not isinstance(days, int) or isinstance(days, bool) or days <= 0:
        text = None
    elif days % 365 == 0:
        n = days // 365
        text = f'{n} year' + ('s' if n > 1 else '')
    else:
        text = f'{days} day' + ('s' if days > 1 else '')
    _retention.update(at=now, text=text)
    return text


# ----------------------------------------------------------- notifications --
#
# Standard Web Push to the Sessions home-screen app, so an alert carries this
# app's name and icon. Each message is encrypted for the phone it goes to
# (RFC 8291: the push service only carries ciphertext) and signed with this
# service's own key (VAPID, RFC 8292), made on first use and kept in PUSH_FILE
# with the phones that signed up. The same scheme as Health's push package.
# It needs the `cryptography` package (Ubuntu: python3-cryptography); without it
# only the notifications are missing.

PUSH_FILE = os.environ.get('PUSH_FILE', '/opt/session-controller/push.json')
# Only real push services are ever called, so a stored "subscription" can't turn
# this into a way to make requests to anything else.
PUSH_HOSTS = ('.push.apple.com', '.googleapis.com', '.mozilla.com', '.notify.windows.com')
PUSH_PHONES_MAX = 20
_PUSH_LOCK = threading.RLock()


def _b64u(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


def _unb64u(text):
    """base64url with or without padding, as browsers differ. ValueError when it is not."""
    return base64.b64decode(text.rstrip('=') + '=' * (-len(text.rstrip('=')) % 4), altchars=b'-_', validate=True)


def _push_load():
    try:
        with open(PUSH_FILE) as f:
            state = json.load(f)
    except FileNotFoundError:
        state = {}
    return {'private': state.get('private', ''), 'public': state.get('public', ''),
            'subs': state.get('subs', [])}


def _push_save(state):
    """Whole or not at all, and readable by this service only: it holds the signing key."""
    tmp = PUSH_FILE + '.tmp'
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
        json.dump(state, f)
    os.replace(tmp, PUSH_FILE)


def push_key():
    """The public key a phone signs up with; the pair is made on first use."""
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ec
    with _PUSH_LOCK:
        state = _push_load()
        if not state['public']:
            key = ec.generate_private_key(ec.SECP256R1())
            state['private'] = _b64u(key.private_bytes(ser.Encoding.DER, ser.PrivateFormat.PKCS8,
                                                       ser.NoEncryption()))
            state['public'] = _b64u(key.public_key().public_bytes(ser.Encoding.X962,
                                                                  ser.PublicFormat.UncompressedPoint))
            _push_save(state)
        return state['public']


def is_push_service(endpoint):
    """Whether endpoint is an https address on a real push service."""
    try:
        u = urlparse(endpoint)
        return (u.scheme == 'https' and '@' not in u.netloc and u.port in (None, 443)
                and not re.search(r'[\x00-\x20\x7f\\]', endpoint)
                and (u.hostname or '').endswith(PUSH_HOSTS))
    except ValueError:
        return False


def push_subscribe(endpoint, p256dh, auth):
    """Store a phone's sign-up: (ok, message). A new or changed one gets a first
    notification at once, which also proves that it arrives."""
    try:
        good = (is_push_service(endpoint) and len(endpoint) <= 1000
                and len(_unb64u(p256dh)) == 65 and len(_unb64u(auth)) == 16)
    except ValueError:
        good = False
    if not good:
        return False, "That is not a phone's push subscription."
    sub = {'endpoint': endpoint, 'p256dh': p256dh, 'auth': auth}
    try:
        push_key()
        with _PUSH_LOCK:
            state = _push_load()
            if sub in state['subs']:
                return True, 'Notifications are on.'
            state['subs'] = ([s for s in state['subs'] if s['endpoint'] != endpoint] + [sub])[-PUSH_PHONES_MAX:]
            _push_save(state)
    except (ImportError, OSError, ValueError) as e:
        log(f'push: could not sign a phone up: {e!r}')
        return False, 'Notifications could not be turned on.'
    log('push: a phone signed up')
    _push_to(state, sub, 'Sessions', 'Notifications are on.', '/')
    return True, 'Notifications are on.'


def _push_seal(plain, phone_key, auth, own=None, salt=None):
    """RFC 8291's aes128gcm encryption. own and salt are fresh each time; a test
    passes the RFC example's."""
    from cryptography.hazmat.primitives import hashes, serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    def derive(secret, salt, info, length):
        return HKDF(hashes.SHA256(), length, salt, info).derive(secret)

    own = own or ec.generate_private_key(ec.SECP256R1())
    salt = salt or os.urandom(16)
    own_key = own.public_key().public_bytes(ser.Encoding.X962, ser.PublicFormat.UncompressedPoint)
    shared = own.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), phone_key))
    secret = derive(shared, auth, b'WebPush: info\0' + phone_key + own_key, 32)
    key = derive(secret, salt, b'Content-Encoding: aes128gcm\0', 16)
    nonce = derive(secret, salt, b'Content-Encoding: nonce\0', 12)
    # One record, so the padding mark is 2 (last record).
    return (salt + (4096).to_bytes(4, 'big') + bytes([len(own_key)]) + own_key
            + AESGCM(key).encrypt(nonce, plain + b'\2', None))


def _push_token(state, host):
    """The signed token that tells the push service who sends: an ES256 JWT, good for 12 hours."""
    from cryptography.hazmat.primitives import hashes, serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    claims = {'aud': 'https://' + host, 'exp': int(time.time()) + 12 * 3600,
              'sub': 'https://session.' + BASE_DOMAIN}
    signing = _b64u(b'{"typ":"JWT","alg":"ES256"}') + '.' + _b64u(json.dumps(claims).encode())
    key = ser.load_der_private_key(_unb64u(state['private']), None)
    r, s = decode_dss_signature(key.sign(signing.encode(), ec.ECDSA(hashes.SHA256())))
    return signing + '.' + _b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))


def _push_post(host, path, body, headers):
    """The push service's status code. http.client, so a redirect is never followed."""
    c = http.client.HTTPSConnection(host, timeout=10)
    try:
        c.request('POST', path, body, headers)
        return c.getresponse().status
    finally:
        c.close()


def _push_to(state, sub, title, body, link):
    """Send one notification to one phone: whether its push service took it.
    A phone the service no longer knows is dropped."""
    if not is_push_service(sub['endpoint']):
        return False
    u = urlparse(sub['endpoint'])
    try:
        sealed = _push_seal(json.dumps({'title': title, 'body': body, 'url': link}).encode(),
                            _unb64u(sub['p256dh']), _unb64u(sub['auth']))
        status = _push_post(u.hostname, u.path + ('?' + u.query if u.query else ''), sealed, {
            'Authorization': f'vapid t={_push_token(state, u.hostname)}, k={state["public"]}',
            'Content-Encoding': 'aes128gcm', 'Content-Type': 'application/octet-stream',
            'TTL': '86400', 'Urgency': 'normal'})
    except Exception as e:      # an alert must never take its sender down
        log(f'push: sending through {u.hostname} failed: {e!r}')
        return False
    if status in (404, 410):
        with _PUSH_LOCK:
            now = _push_load()
            now['subs'] = [s for s in now['subs'] if s['endpoint'] != sub['endpoint']]
            _push_save(now)
        log(f'push: {u.hostname} no longer knows a phone; dropped it')
        return False
    if status // 100 != 2:
        log(f'push: {u.hostname} answered {status}')
        return False
    return True


def push_send(title, body, link='/'):
    """Send to every signed-up phone: whether any push service took it."""
    try:
        with _PUSH_LOCK:
            state = _push_load()
    except (OSError, ValueError) as e:
        log(f'push: could not read {PUSH_FILE}: {e!r}')
        return False
    return any([_push_to(state, sub, title, body, link) for sub in state['subs']])


# Health's local inbox on this server, for while no phone takes this app's own notifications.
HEALTH_NOTIFY_URL = os.environ.get('HEALTH_NOTIFY_URL', 'http://127.0.0.1:8201/notify')


def _notify(title, body):
    """Send an alert from this app, or through Health when no phone took it."""
    if push_send(title, body):
        return True
    req = urllib.request.Request(HEALTH_NOTIFY_URL, method='POST', headers={'Content-Type': 'application/json'},
                                 data=json.dumps({'title': title, 'message': body,
                                                  'url': f'https://session.{BASE_DOMAIN}/'}).encode())
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status == 200
    except Exception as e:
        log(f'notify: Health did not take it either: {e!r}')
        return False


# Which sign-in alerts went out, so a restart does not repeat them.
SIGNIN_ALERT_FILE = os.environ.get('SIGNIN_ALERT_FILE', '/opt/session-controller/signin-alert.json')


def _until_text(seconds):
    h = int(seconds // 3600)
    if h >= 48:
        return f'in {h // 24} days'
    if h >= 24:
        return 'in 1 day'
    if h >= 2:
        return f'in {h} hours'
    return 'within the hour'


def _signin_alert(value, sure, sent, now):
    """(alert, sent after it): alert is (title, body), or None with nothing to say.
    One warning per sign-in, one alert when it has ended. Nothing new on 'out'
    while Claude itself could not be asked."""
    if value['state'] == 'out':
        if not sure or sent.get('down'):
            return None, sent
        return (('Claude is signed out', "Sessions and scheduled Claude jobs can't run. Tap to sign in again."),
                {**sent, 'down': True})
    sent = {**sent, 'down': False}
    if value['state'] == 'soon' and sent.get('warned_for') != value['ends']:
        return (('Claude sign-in runs out soon',
                 f"It ends {_until_text(value['ends'] - now)}. Tap to sign in again."),
                {**sent, 'warned_for': value['ends']})
    return None, sent


def _signin_watch():
    """One look at the sign-in. An alert nobody took is tried again at the next look."""
    value = signin_status(fresh=True)
    if value is None:           # a container that is down says nothing about the sign-in
        return
    with _SIGNIN_LOCK:
        sure = _signin_cache['sure']
    try:
        with open(SIGNIN_ALERT_FILE) as f:
            sent = json.load(f)
    except (OSError, ValueError):
        sent = {}
    alert, after = _signin_alert(value, sure, sent, time.time())
    if alert:
        ok = _notify(*alert)
        log(f'sign-in alert: {alert[0]} ({"sent" if ok else "nobody took it"})')
        if not ok:
            return
    if after != sent:
        tmp = SIGNIN_ALERT_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(after, f)
        os.replace(tmp, SIGNIN_ALERT_FILE)


def _signin_watch_loop():
    while True:
        try:
            _signin_watch()
        except Exception as e:
            log(f'sign-in watch failed: {e!r}')
        time.sleep(600)


# Draws each notification. iOS ends the sign-up of an app that takes a push without showing one, so every
# push shows. No fetch handler: page loads must not wait for this worker to start.
PUSH_WORKER = r"""self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('push', e => {
  let m = {};
  try { m = e.data ? e.data.json() : {}; } catch (_) {}
  e.waitUntil(self.registration.showNotification(m.title || 'Sessions', {
    body: m.body || '', icon: '/icon-192.png', silent: true, data: {url: m.url || '/'}}));
});
// An app already open is only brought forward, never reloaded: its list and sign-in card keep themselves current.
self.addEventListener('notificationclick', e => {
  e.notification.close();
  const url = new URL((e.notification.data && e.notification.data.url) || '/', self.location.origin).href;
  e.waitUntil(self.clients.matchAll({type: 'window', includeUncontrolled: true}).then(open =>
    open.length ? open[0].focus() : self.clients.openWindow(url)));
});
"""


# ------------------------------------------------------- context windows --

# Every session runs in a 200k window: past that each step re-reads so much
# that the plan drains fast. A session on a huge task (a whole-app redesign
# full of screenshots) can be given a bigger one for that task only. Each
# compaction refills ~95k by itself (instructions, skill list), so in 200k such
# a session compacted every 3-13 minutes.
#
# Two files, so no two writers share one: `context-limits.json` is the wish
# ({name: tokens}), written by hand or by a helper tool and cleared when the task ends; `context-running.json` is what each
# session was actually launched with, written only here. The window is fixed
# for the life of a process, so a change only lands by restarting the session:
# a raise does that at once (it asked to be cut off mid-step and told to carry
# on), a reset waits until the session has sat idle for CTX_RESET_IDLE.
#
# Scaling context: this server also writes the wish itself. A session is scaled
# up to CTX_SCALE_SIZE when, on its own, it compacts
#   - CTX_SCALE_UP_COMPACTS times within CTX_SCALE_UP_WITHIN, or
#   - twice within CTX_BURST_WITHIN (a burst: a third nearly always follows), or
#   - once, if it had a burst in the last CTX_BURST_REMEMBER.
# The last two only while it is working. Replayed over five weeks of sessions
# (2026-12-25) they prevent about 125 compactions where the first alone
# prevented 11. How full a session is right after compacting predicted little.
# A raise by the third rule does not renew the memory of the burst, so a session
# has to show the need again every few days. Any raised session that
# has gone CTX_SCALE_DOWN_QUIET without compacting is scaled back down (which
# then waits for it to be idle, like any reset). At most CTX_SCALE_MAX live
# sessions run raised at once, since every step of a bigger session costs more.
# Only automatic compactions count: the hourly timer's /compact is "manual".
CTX_DEFAULT = 200_000
CTX_SCALE_SIZE = 400_000
CTX_SCALE_UP_COMPACTS = 3
CTX_SCALE_UP_WITHIN = 3600
CTX_BURST_WITHIN = 1200
CTX_BURST_REMEMBER = 3 * 86400
CTX_SCALE_DOWN_QUIET = 7200
CTX_SCALE_MAX = 3
CTX_GIVE_UP = 3          # restarts for one window change before it stops trying
CTX_FIRST_LOOK = 32_000_000   # bytes of a transcript read the first time it is seen
CTX_OVERLAP = 65_536     # re-read on each pass, so a record cut mid-write is not lost
CTX_LIMITS_PATH = CLAUDE_DIR + '/state/context-limits.json'
CTX_RUNNING_PATH = CLAUDE_DIR + '/state/context-running.json'
CTX_BURSTS_PATH = CLAUDE_DIR + '/state/context-bursts.json'   # name -> epoch of its last burst
CTX_RESET_IDLE = 600
CTX_RETRY = 600          # a restart that did not take is tried again after this
# Not a message: the session is told to pick its cut-off turn up by itself, with
# Claude Code's own hidden note, so nothing shows in the chat (user 2026-12-25).
CONTINUE_HIDDEN = '<continue the cut-off turn, hidden>'
CARRY_ON_WAIT = 90       # a session that has not started working by then gets the message
# The visible one, for when the hidden way does not apply or did not take.
CTX_RAISE_PROMPT = ('You were restarted with a larger context window for this big task; '
                    'carry on exactly where you left off.')
# Added when its helpers were paused for the restart (hooks/pause-for-restart.py).
CTX_RESUME_HELPERS = (' Your helpers were paused for the restart and reported where they stopped: '
                      'start them again from those reports.')
CTX_PAUSE_DIR = CLAUDE_DIR + '/state/ctx-pause'
_CTX_PAUSED = {}         # session id -> when its helpers were asked to pause
_CTX_RUNNING = None      # name -> window launched with; None until first read
_CTX_TRIED = {}          # name -> when a restart for a new window was last tried
_CTX_TRIES = {}          # name -> (window, restarts tried for it)
_CTX_LAST_RAISED = {}    # name -> when it was last seen with a raise standing
_COMPACT_SEEN = {}       # transcript path -> (bytes read up to, {timestamp: epoch})
_CTX_LOCK = threading.Lock()


def _read_json(path):
    r = docker_exec('cat', path, timeout=15)
    try:
        d = json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else {}
    except ValueError:
        log(f'{path} is not valid JSON; ignoring it')
        d = {}
    return d if isinstance(d, dict) else {}


def window_tokens(v):
    """400000, '400k', '1M' -> tokens; None for anything else or out of range."""
    if isinstance(v, str):
        m = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*([kKmM]?)\s*', v)
        if not m:
            return None
        v = float(m.group(1)) * {'': 1, 'k': 1e3, 'm': 1e6}[m.group(2).lower()]
    if isinstance(v, (int, float)) and not isinstance(v, bool) and 100_000 <= v <= 1_000_000:
        return int(v)
    return None


def wanted_windows():
    """{name: tokens} asked for in context-limits.json; bad entries dropped."""
    out = {}
    for name, v in _read_json(CTX_LIMITS_PATH).items():
        n = window_tokens(v.get('window') if isinstance(v, dict) else v)
        if n and n != CTX_DEFAULT:
            out[name] = n
    return out


def running_windows():
    global _CTX_RUNNING
    with _CTX_LOCK:
        if _CTX_RUNNING is None:
            _CTX_RUNNING = {k: v for k, v in _read_json(CTX_RUNNING_PATH).items()
                            if window_tokens(v)}
        return dict(_CTX_RUNNING)


def note_running_window(title, window):
    """Remember the window `title` was launched with (None = the default)."""
    global _CTX_RUNNING
    running_windows()
    # The write stays under the lock: two sessions restarted together wrote
    # the same temporary file at once and left it half one, half the other.
    with _CTX_LOCK:
        if window and window != CTX_DEFAULT:
            _CTX_RUNNING[title] = window
        else:
            _CTX_RUNNING.pop(title, None)
        body = json.dumps(_CTX_RUNNING, indent=1, sort_keys=True)
        docker_exec('sh', '-c', 'mkdir -p "$(dirname "$1")" && cat > "$1.$$" && mv "$1.$$" "$1"',
                    'sh', CTX_RUNNING_PATH, input=body, timeout=15)


def window_for(title):
    return running_windows().get(title or '', CTX_DEFAULT)


HELPER_STALE = 6 * 3600   # a helper silent this long died with its session; it no longer counts


def helpers_running(session_id):
    """How many helpers (subagents) of a session are still working. They run inside the session's own
    process, so the session can look idle while they work, and a restart kills them and loses their
    work. A running helper's meta file has no "finished"; one silent for HELPER_STALE is dead."""
    script = ('n=0; now=$(date +%s); for m in "$1"/*.meta.json; do [ -e "$m" ] || continue; '
              'grep -Eq \'"finished": ?true\' "$m" && continue; f="${m%.meta.json}.jsonl"; '
              '[ -e "$f" ] || f=$m; [ $((now - $(stat -c %Y "$f"))) -lt "$2" ] && n=$((n + 1)); done; echo $n')
    r = docker_exec('sh', '-c', script, 'sh', f'{PROJECT_DIR}/{session_id}/subagents', str(HELPER_STALE),
                    timeout=15)
    try:
        return int((r.stdout or '0').strip() or 0)
    except ValueError:
        return 0


def request_pause(session_id, window, now):
    """Ask a session's helpers to stop and report, so it can be restarted
    without losing their work. Read by hooks/pause-for-restart.py."""
    _CTX_PAUSED[session_id] = now
    body = json.dumps({'at': now, 'window': window})
    docker_exec('sh', '-c', 'mkdir -p "$(dirname "$1")" && cat > "$1.$$" && mv "$1.$$" "$1"',
                'sh', f'{CTX_PAUSE_DIR}/{session_id}.json', input=body, timeout=15)
    log(f'scaling context: asked {session_id} to pause its helpers for a restart')


def clear_pause(session_id):
    """Withdraw a pause request: the session was restarted or no longer needs it."""
    if _CTX_PAUSED.pop(session_id, None) is None:
        return
    docker_exec('rm', '-f', f'{CTX_PAUSE_DIR}/{session_id}.json',
                f'{CTX_PAUSE_DIR}/{session_id}.told', timeout=15)


def context_check(now=None, live=None, wanted=None):
    """One pass: restart a session whose window should change. Returns
    [(session_id, name, new_window, prompt)] it started restarting."""
    now = now or time.time()
    live = live_sessions() if live is None else live
    wanted = wanted_windows() if wanted is None else wanted
    running = running_windows()
    started = []
    for session_id, e in live.items():
        name = e.get('name') or ''
        if e.get('helper') or not name:
            continue
        has, want = running.get(name, CTX_DEFAULT), wanted.get(name, CTX_DEFAULT)
        if want <= has and session_id in _CTX_PAUSED:
            clear_pause(session_id)
        if has == want or now - _CTX_TRIED.get(name, 0) < CTX_RETRY:
            continue
        # A change that did not land after a few restarts is left alone, so a
        # session is never restarted over and over; a new wish starts afresh.
        tries = _CTX_TRIES.get(name)
        if tries and tries[0] == want and tries[1] >= CTX_GIVE_UP:
            continue
        # A session waiting out the usage limit is restarted by that watcher.
        if session_id in _LIMIT_WAITS:
            continue
        # Never while its helpers work: the restart would kill them. For a raise the
        # session is asked to pause them (they report where they stopped and end);
        # the restart follows once none is left. Asked again next pass.
        if helpers_running(session_id):
            if want > has and session_id not in _CTX_PAUSED:
                request_pause(session_id, want, now)
            continue
        prompt = None
        if want > has:
            if session_id in _CTX_PAUSED:
                prompt = CTX_RAISE_PROMPT + CTX_RESUME_HELPERS
            elif e.get('status') == 'busy':
                prompt = CONTINUE_HIDDEN
            elif e.get('commands'):
                # Between turns, waiting for a command the restart ends: no turn
                # to pick up, and nothing else would wake it.
                prompt = CTX_RAISE_PROMPT
            # Idle with nothing running: it comes back idle, with nothing to say.
        else:
            # Back to normal only once nothing is happening, so the restart
            # interrupts no work and, coming between turns, needs no "continue".
            last = _LAST_CACHE.get(f'{PROJECT_DIR}/{session_id}.jsonl')
            if (e.get('status') == 'busy' or e.get('commands') or not last
                    or now - last < CTX_RESET_IDLE):
                continue
        _CTX_TRIED[name] = now
        n = tries[1] + 1 if tries and tries[0] == want else 1
        _CTX_TRIES[name] = (want, n)
        if n == CTX_GIVE_UP:
            log(f'scaling context: last try for {name!r} at {want // 1000}k')
        started.append((session_id, name, want, prompt))
    return started


def compactions(paths):
    """{path: [epoch of each automatic compaction]} for transcripts in `paths`.

    Read a piece at a time: each pass reads only what was added since the last
    one (plus a small overlap, deduplicated by timestamp), because transcripts
    run to hundreds of MB. The first look reads the last CTX_FIRST_LOOK bytes.
    """
    args = []
    for p in paths:
        got = _COMPACT_SEEN.get(p)
        args += [p, str(max(0, got[0] - CTX_OVERLAP) if got else -1)]
    if not args:
        return {}
    script = (
        'while [ $# -ge 2 ]; do p=$1; o=$2; shift 2; '
        's=$(stat -c %s "$p" 2>/dev/null) || continue; echo "@@$s $p"; '
        f'if [ "$o" -lt 0 ]; then o=$((s - {CTX_FIRST_LOOK})); [ "$o" -lt 0 ] && o=0; fi; '
        '[ "$s" -gt "$o" ] || continue; '
        'tail -c +$((o + 1)) "$p" | grep -a -F \'"compact_boundary"\' | '
        'awk \'{ t=""; g=""; v=$0; '
        'while (match(v, /"timestamp":"[^"]+"/)) { t=substr(v, RSTART+13, RLENGTH-14); v=substr(v, RSTART+RLENGTH) } '
        'if (match($0, /"trigger":"[a-z]+"/)) g=substr($0, RSTART+11, RLENGTH-12); '
        'print "C " g " " t }\'; done')
    r = docker_exec('sh', '-c', script, 'sh', *args, timeout=60)
    cur = None
    cutoff = time.time() - 2 * CTX_SCALE_DOWN_QUIET
    for line in r.stdout.splitlines():
        if line.startswith('@@'):
            size, _, cur = line[2:].partition(' ')
            seen = _COMPACT_SEEN.get(cur, (0, {}))[1]
            _COMPACT_SEEN[cur] = (int(size), {t: e for t, e in seen.items() if e > cutoff})
        elif cur and line.startswith('C auto '):
            ts = line[7:].strip()
            at = iso_epoch(ts)
            if at and at > cutoff:
                _COMPACT_SEEN[cur][1][ts] = at
    for p in [p for p in _COMPACT_SEEN if p not in paths]:
        del _COMPACT_SEEN[p]
    return {p: sorted(_COMPACT_SEEN[p][1].values()) for p in paths if p in _COMPACT_SEEN}


def recent_compactions(path, now=None):
    """How many times the session in transcript `path` compacted by itself in
    the last CTX_SCALE_UP_WITHIN, from what the scaling scan has read (it runs
    every minute); None if that scan has not read this transcript yet. Shown on
    its card, so you can see a session getting close to being scaled up."""
    now = now or time.time()
    got = _COMPACT_SEEN.get(path)
    if not got:
        return None
    return sum(1 for t in list(got[1].values()) if now - t < CTX_SCALE_UP_WITHIN)


def _since_epoch(v):
    try:
        return calendar.timegm(time.strptime(str(v.get('since', '')), '%Y-%m-%d %H:%M'))
    except (ValueError, AttributeError):
        return 0


def had_burst(ts, now):
    """When this session last compacted twice within CTX_BURST_WITHIN, if that
    was in the last CTX_SCALE_UP_WITHIN; else 0. `ts` is sorted."""
    return max([b for a, b in zip(ts, ts[1:])
                if b - a < CTX_BURST_WITHIN and now - b < CTX_SCALE_UP_WITHIN], default=0)


def scale_plan(now, live, limits, compacts, bursts=None):
    """Which sessions to scale up and which to scale back down.

    `limits` is context-limits.json as read, `compacts` name -> [epochs of
    automatic compactions] for the live sessions read this pass, `bursts`
    name -> epoch of its last burst. Returns (up, down): {name: why} to raise
    to CTX_SCALE_SIZE, names whose wish to drop.
    """
    bursts = bursts or {}
    working = {e.get('name') for e in live.values() if e.get('status') == 'busy'}
    names = {e.get('name') for e in live.values()
             if e.get('name') and not e.get('helper')}
    raised = {k for k, v in limits.items()
              if (window_tokens(v.get('window') if isinstance(v, dict) else v) or 0) > CTX_DEFAULT}
    down = []
    for name in sorted(raised):
        if name in names and name not in compacts:
            continue              # not read yet: no way to know it is quiet
        last = max([_since_epoch(limits[name])] + compacts.get(name, []))
        if now - last >= CTX_SCALE_DOWN_QUIET:
            down.append(name)
    slots = CTX_SCALE_MAX - len((raised - set(down)) & names)
    asks = []
    for name, ts in compacts.items():
        if name not in names or name in raised:
            continue
        # What it did before or during its last raise is spent: a raise dropped
        # when its task ended must not come straight back for the same reasons.
        ts = [t for t in ts if t > _CTX_LAST_RAISED.get(name, 0)]
        n = sum(1 for t in ts if now - t < CTX_SCALE_UP_WITHIN)
        why = None
        if n >= CTX_SCALE_UP_COMPACTS:
            why = f'{n} compactions in the last hour'
        elif name in working and ts and now - ts[-1] < CTX_BURST_WITHIN:
            if had_burst(ts, now):
                why = f'2 compactions within {CTX_BURST_WITHIN // 60} minutes'
            elif 0 <= now - bursts.get(name, 0) < CTX_BURST_REMEMBER:
                why = 'compacted, and kept compacting on a recent day'
        if why:
            asks.append((-n, name, why))
    up = {name: why for _, name, why in sorted(asks)[:max(0, slots)]}
    return up, down


def note_bursts(compacts, bursts, now):
    """Remember each session's latest burst across restarts of this server.
    Returns the updated {name: epoch}; written only when it changed."""
    new = {k: v for k, v in bursts.items()
           if isinstance(v, (int, float)) and now - v < CTX_BURST_REMEMBER}
    for name, ts in compacts.items():
        at = had_burst(ts, now)
        if at > new.get(name, 0):
            new[name] = at
    if new != bursts:
        docker_exec('sh', '-c', 'mkdir -p "$(dirname "$1")" && cat > "$1.$$" && mv "$1.$$" "$1"',
                    'sh', CTX_BURSTS_PATH, input=json.dumps(new, indent=1, sort_keys=True), timeout=15)
    return new


def write_limits(up, down, now):
    """Apply a scaling plan to context-limits.json, re-read just before writing
    so a raise or reset someone else made a moment ago is kept."""
    with _CTX_LOCK:
        d = _read_json(CTX_LIMITS_PATH)
        for name in down:
            d.pop(name, None)
        for name in up:
            d[name] = {'window': f'{CTX_SCALE_SIZE // 1000}k', 'by': 'scaling context',
                       'since': time.strftime('%Y-%m-%d %H:%M', time.gmtime(now))}
        body = json.dumps(d, indent=1, sort_keys=True)
        docker_exec('sh', '-c', 'mkdir -p "$(dirname "$1")" && cat > "$1.$$" && mv "$1.$$" "$1"',
                    'sh', CTX_LIMITS_PATH, input=body, timeout=15)


def scale_context(now=None, live=None):
    now = now or time.time()
    live = live_sessions() if live is None else live
    by_path = {f'{PROJECT_DIR}/{sid}.jsonl': e.get('name') for sid, e in live.items()
               if e.get('name') and not e.get('helper')}
    compacts = {by_path[p]: ts for p, ts in compactions(list(by_path)).items()}
    limits = _read_json(CTX_LIMITS_PATH)
    bursts = note_bursts(compacts, _read_json(CTX_BURSTS_PATH), now)
    up, down = scale_plan(now, live, limits, compacts, bursts)
    for name in set(limits) - set(down):
        _CTX_LAST_RAISED[name] = now
    if up or down:
        for name, why in up.items():
            log(f'scaling context: {name!r} up to {CTX_SCALE_SIZE // 1000}k ({why})')
        for name in down:
            log(f'scaling context: {name!r} back to {CTX_DEFAULT // 1000}k (quiet for 2 hours)')
        write_limits(up, down, now)
    return up, down


def context_restarts(start=None, checked=None):
    """Start the restarts one context_check pass asks for; returns
    [(session_id, name, prompt, compact_over)] as handed to restart_session.

    A window that goes DOWN (prompt None; so is the raise of an idle session,
    where it changes nothing) is handed the new window as compact_over, so a session still carrying more than that is
    compacted while it is stopped and comes back small, rather than at 200k
    with 300k in it and a compaction waiting on its next message."""
    start = start or (lambda *a: threading.Thread(target=restart_session, args=a,
                                                  daemon=True).start())
    out = []
    for session_id, name, want, prompt in (context_check() if checked is None else checked):
        log(f'context window: restarting {session_id} ({name!r}) at {want // 1000}k')
        compact_over = None if prompt else want
        start(session_id, name, prompt, 'context window', compact_over)
        out.append((session_id, name, prompt, compact_over))
    return out


def _context_loop():
    while True:
        try:
            scale_context()
        except Exception as e:     # one bad pass must not end the watcher
            log(f'scaling context failed: {e!r}')
        try:
            context_restarts()
        except Exception as e:     # one bad pass must not end the watcher
            log(f'context check failed: {e!r}')
        time.sleep(LIMIT_CHECK_EVERY)


def launch_key(session_id, title):
    """Filename the launcher writes its record to.

    A resume has an id; a new session does not yet have one — it invents its
    own — so it is tracked by title, the same way _watch_new does. Slugged
    rather than quoted because this becomes a path.
    """
    if session_id:
        return session_id
    return 'new-' + re.sub(r'[^A-Za-z0-9_-]', '_', title)[:60]


def launch(session_id, title, fork=False, prompt=None):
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
    # Before the old debug log goes: it holds any model or effort the user
    # picked for this session since its last launch (launch_model saves them).
    model, effort = launch_model(session_id, title)
    docker_exec('rm', '-f', log_path, dbg_path, timeout=15)
    args = [
        'docker', 'exec', '-d', '-u', 'coder',
        '-e', f'HOME={HOME_DIR}',
        '-e', 'DISABLE_AUTOUPDATER=1',
        '-e', f'LAUNCH_LOG={log_path}',
        '-e', f'CLAUDE_BIN={claude_binary()}',
        *(['-e', 'CLAUDE_CODE_RESUME_INTERRUPTED_TURN=1'] if prompt == CONTINUE_HIDDEN else []),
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
    if model:
        args += ['--model', model]
    if effort:
        args += ['--effort', effort]
    window = wanted_windows().get(title or '')
    if window:
        args += ['--autocompact', f'{window // 1000}k']
    # Each title is joined to its option with "=": as a word of its own, a title
    # starting with a dash ("--print") was read as another launch option.
    if title:
        args += [f'--name={title}']
    # --remote-control's name argument is optional; with no title, leaving it
    # off lets claude pick its own rather than inventing a placeholder.
    args += [f'--remote-control={title}' if title else '--remote-control']
    # A message for the session to send as soon as it is up. After `--` so it
    # can never be read as --remote-control's optional name, which is what it
    # would become on a launch with no title.
    if prompt and prompt != CONTINUE_HIDDEN:
        args += ['--', prompt]
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError) as e:
        return f'launch failed: {e!r}'
    if r.returncode != 0:
        return (r.stderr or r.stdout or 'docker exec failed').strip()[:300]
    if title:
        note_running_window(title, window)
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


_SCOPE = {'path': None}


def container_scope():
    """cgroup path of the workspace container, or None.

    The container is recreated whenever the Coder workspace restarts and its
    id — and so this path — changes with it. A hard-coded path goes stale
    silently and the guard below then falls open. So the path is kept only
    while it exists: the old container's directory goes away with it, and the
    next call asks docker again. Asking on every call cost a docker inspect
    per page load, 0.15-0.35 s of it while builds kept the VPS busy.
    """
    path = _SCOPE['path']
    if path and os.path.isdir(path):
        return path
    try:
        r = subprocess.run(['docker', 'inspect', '-f', '{{.Id}}', CONTAINER],
                           capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return None
        path = f'/sys/fs/cgroup/system.slice/docker-{r.stdout.strip()}.scope'
        if not os.path.isdir(path):
            return None
        _SCOPE['path'] = path
        return path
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


def memory_low(headroom_mb, available_mb):
    """True while memory_gate would refuse a launch, so the page can say so first.

    Uses the droppable headroom (the page cache the gate reclaims before it
    decides), so it warns only when a resume would really be turned away."""
    return ((headroom_mb is not None and headroom_mb < MIN_CONTAINER_HEADROOM_MB) or
            (available_mb is not None and available_mb < MIN_AVAILABLE_MB))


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


def compact_run(argv):
    """Whether a claude process is a headless `--resume <id> -p /compact`: the
    hourly sweep or a lowered context window shrinking a STOPPED session. It
    registers under that session's own id, like a helper, which put a named
    session under Helpers as Busy."""
    words = argv.split()
    return '--resume' in words and '-p' in words and '/compact' in words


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
    r = docker_exec('sh', '-c', LIVE_SCRIPT, timeout=25)
    if r.returncode != 0:
        return {}
    return parse_live(r.stdout.splitlines())


LIVE_SCRIPT = (
    'echo ===REG; '
    f'for f in {SESSIONS_DIR}/*.json; do [ -f "$f" ] || continue; '
    'echo "--$f"; cat "$f" 2>/dev/null; echo; done; '
    'echo ===CLAIMS; '
    f'for f in {CLAIMS_DIR}/*.json; do [ -f "$f" ] || continue; '
    'echo "--$f"; cat "$f" 2>/dev/null; echo; done; '
    'echo ===PROC; '
    # read is the shell's own, so these cost no new process each; this loop
    # runs for every process in the container on every refresh, and starting
    # cut and sed for each one was most of what the refresh spent here.
    'for d in /proc/[0-9]*; do [ -r "$d/cmdline" ] || continue; '
    'rss=; pp=; '
    # field 2 of statm is resident pages; 4KB each. Cheap, and it is the
    # number that decides what is worth stopping when the container is full.
    '{ read -r _ rss _ < "$d/statm"; } 2>/dev/null; '
    # The parent pid, so a session's running commands can be found: each
    # Bash tool call, foreground or background, is a shell under it.
    '{ while read -r k v; do [ "$k" = PPid: ] && { pp=$v; break; }; done < "$d/status"; } 2>/dev/null; '
    'printf "%s %s %s " "${d#/proc/}" "$rss" "$pp"; '
    'tr "\\0" " " < "$d/cmdline" 2>/dev/null; '
    'echo; done'
)


# A session on hold waits for something that wakes it: a deploy, a test, another session's go. Those
# take minutes. A hold older than this is a wait on the outside world (a letter, the user's call),
# which nothing on the VPS will answer, so the card goes back to Idle instead of looking busy for days.
HOLD_MAX_S = 2 * 3600


def fresh_hold(since):
    try:
        return time.time() - float(since or 0) <= HOLD_MAX_S
    except (TypeError, ValueError):
        return False


def parse_live(lines):
    """live_sessions() from the output of LIVE_SCRIPT."""
    section = None
    reg_raw = []      # (pid, parsed json)
    claims = {}       # session id -> since when it has been on hold
    procs = {}        # pid -> argv string
    shells = {}       # parent pid -> number of shells running under it
    cur_file, buf = None, []

    def flush():
        if cur_file is None:
            return
        try:
            obj = json.loads(''.join(buf))
        except ValueError:
            return
        if section == 'claims':
            w = obj.get('waiting') if isinstance(obj, dict) else None
            if isinstance(w, dict) and w.get('what') and obj.get('session') and fresh_hold(w.get('since')):
                claims[obj['session']] = {'since': w.get('since') or 0}
            return
        base = os.path.basename(cur_file)
        try:
            reg_raw.append((int(base[:-5]), obj))
        except ValueError:
            pass

    for line in lines:
        if line == '===REG':
            section = 'reg'
            continue
        if line == '===CLAIMS':
            flush()
            cur_file, buf = None, []
            section = 'claims'
            continue
        if line == '===PROC':
            flush()
            cur_file, buf = None, []
            section = 'proc'
            continue
        if section in ('reg', 'claims'):
            if line.startswith('--'):
                flush()
                cur_file, buf = line[2:], []
            elif cur_file is not None:
                buf.append(line)
        elif section == 'proc':
            pid_str, _, rest = line.partition(' ')
            pages, _, rest = rest.partition(' ')
            ppid, _, argv = rest.partition(' ')
            if os.path.basename(argv.split(' ', 1)[0]) in ('bash', 'sh', 'zsh'):
                shells[ppid] = shells.get(ppid, 0) + 1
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
            # The id in the session's claude.ai link, which is also what a commit's
            # Claude-Session line names — Health matches it to say which session
            # started a deploy.
            'bridge_id': obj.get('bridgeSessionId') or '',
            # When the process started, which is the only thing about a live
            # session that does NOT change while it runs — so it is what the
            # list is ordered by. See the sort in sessions().
            'started': obj.get('startedAt') or 0,
            'rss_mb': procs[pid][1],
            # Commands still running, background ones included. Claude reports
            # "idle" while a background command runs, so the status alone
            # cannot say a session is doing nothing.
            'commands': shells.get(str(pid), 0),
            # `sdk-cli` is not a session anyone is sitting in: it is a headless
            # `claude -p` a hook started (the precompact distiller, mostly).
            # They register like real sessions, cost ~300MB each, and vanish on
            # their own — so they need to be labelled rather than mistaken for
            # a session worth keeping when the container is full.
            'helper': obj.get('entrypoint') == 'sdk-cli',
            'compacting': compact_run(procs[pid][0]),
            'waiting': claims.get(session_id),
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
                           'rss_mb': rss_mb, 'helper': False,
                           'compacting': compact_run(argv),
                           'commands': shells.get(str(pid), 0)}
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
    forget_limit_wait(session_id)
    log(f'stopped {session_id} (pid {entry["pid"]})')
    return True, 'Stopping…'


def stop_all():
    """Stop every running session, each exactly the way its own Stop would.

    One at a time through stop(), not one bulk kill, so every session gets its
    stop intent marked and its TERM — a session stopped here must not be
    reported afterwards as having gone down on its own.

    Helpers (a hook's headless `claude -p`, mostly the precompact distiller)
    are left alone: the page counts them apart from Running, they end on their
    own, and stopping one mid-run loses the summary it was writing.
    """
    ids = [sid for sid, e in live_sessions().items() if not e.get('helper')]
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

def jsonl_stats():
    """transcript path -> (mtime, size), for every session on disk."""
    r = docker_exec(
        'sh', '-c',
        f"find {PROJECT_DIR} -maxdepth 1 -name '*.jsonl' -printf '%T@ %s %p\\n'",
    )
    stats = {}
    for line in r.stdout.splitlines():
        if not line.strip():
            continue
        mtime_str, _, rest = line.partition(' ')
        size_str, _, path = rest.partition(' ')
        try:
            stats[path] = (float(mtime_str), int(size_str))
        except ValueError:
            pass
    return stats


def jsonl_mtimes():
    """transcript path -> mtime, for every session on disk."""
    return {p: st[0] for p, st in jsonl_stats().items()}


_CTX_CACHE = {}          # transcript path -> (mtime, tokens)
_AFTER_CACHE = {}        # transcript path -> about what it carries since a compaction, or None
_MODEL_CACHE = {}        # transcript path -> (model, effort) of its last real turn
_LAST_CACHE = {}         # transcript path -> epoch seconds of its last real reply
_LINK_CACHE = {}         # transcript path -> 'session_…', its page in the Claude app
CTX_TAIL_BYTES = 1_000_000
CTX_BATCH = 40           # files per shell invocation; see the argv cap below
CTX_KEYS = ('input_tokens', 'cache_read_input_tokens',
            'cache_creation_input_tokens', 'output_tokens')
# The structural flag on a compaction record, NOT the summary's opening prose.
# Matching the prose misreads any session that merely *discusses* compaction.
COMPACT_RECORD = '"isCompactSummary":true'
CTX_COMPACTED = -1       # compacted since its last measurable turn
# A compaction records the size of what it kept (postTokens), but not the part
# every request carries besides: Claude Code's own instructions, the tools and
# the rules and files attached again. That part was 47k to 75k over 222
# compactions in December 2026; adding 55k lands within 5k of the next turn's
# real size half the time and within 14k nine times in ten. Shown as "~80k" and
# used for nothing else: what decides on a restart or a compaction still sees
# CTX_COMPACTED.
CTX_FIXED_PART = 55_000
CTX_WARN = 200_000       # the point past which compacting pays for itself


# A compaction writes its summary but NO new usage record, so the last usage
# line still reports the pre-compaction size. Reporting that shows a
# freshly-compacted session as untouched — exactly when someone is looking at
# it. If the summary is newer than the last usage, say COMPACTED and let the
# next real turn supply a number; until then POST gives the size it recorded.
# ...and an all-zero usage block is not a measurement either. claude writes a
# placeholder assistant record for an interrupted turn or an API error — model
# "<synthetic>", every counter 0. It matches /"usage"/ like a real turn, so
# taking the last match reported a session as carrying 0 tokens. Worse, it
# sticks: nothing later overwrites it, so the row reads 0 forever. In one
# measurement a session showed 0 against a real 800,000. Require a non-zero
# digit somewhere in the block, so only a turn that actually cost tokens counts
# as the latest measurement.
# The same turn says which model answered and at what effort, so the card can
# show both: the first "model" on the line is the message's own (it comes before
# the content), and the last "effort" is the turn's (it comes after) — a tool
# call in between can name either, an agent's model or effort among them.
# Printed before COMPACTED: a compaction changes the size, not the model.
# ...and when that turn happened, which is when the session was last really used.
# The file's mtime is not: the hourly compaction and the bridge's bookkeeping
# write to idle transcripts, so a session last used at midnight read "2h ago"
# after a midday compaction. The record's own timestamp comes after
# its message, so the last match on the line is it, not a key inside a tool call.
# ...and the session's page in the Claude app: a session keeps the same one for
# life, and its transcript repeats it in a "bridge-session" record every few dozen
# KB, so a tail always has it. A session being resumed can then be opened in the
# app at the tap, before it is up (see the page's linkOf).
_CTX_KEYS_RE = '|'.join(CTX_KEYS)
CTX_AWK = (f'/"type":"assistant"/ && /"usage"/ && /"({_CTX_KEYS_RE})":[1-9]/ '
           '{ u=$0; un=NR } '
           f'/{COMPACT_RECORD}/ {{ sn=NR }} '
           '/"subtype":"compact_boundary"/ { pt=""; '
           'if (match($0, /"postTokens":[0-9]+/)) pt=substr($0, RSTART+13, RLENGTH-13) } '
           '/"type":"bridge-session"/ { b=$0 } '
           'END { if (match(b, /"bridgeSessionId":"cse_[A-Za-z0-9]+"/)) print "BRIDGE " substr(b, RSTART+23, RLENGTH-24); '
           'if (match(u, /"model":"[^"]+"/)) print "MODEL " substr(u, RSTART+9, RLENGTH-10); '
           'v=u; e=""; while (match(v, /"effort":"[a-z]+"/)) '
           '{ e=substr(v, RSTART+10, RLENGTH-11); v=substr(v, RSTART+RLENGTH) } '
           'if (e != "") print "EFFORT " e; '
           'v=u; t=""; while (match(v, /"timestamp":"[^"]+"/)) '
           '{ t=substr(v, RSTART+13, RLENGTH-14); v=substr(v, RSTART+RLENGTH) } '
           'if (t != "") print "LAST " t; '
           'if (sn > un) { if (pt != "") print "POST " pt; print "COMPACTED"; exit } '
           f'while (match(u, /"({_CTX_KEYS_RE})":[0-9]+/)) '
           '{ print substr(u, RSTART, RLENGTH); u = substr(u, RSTART+RLENGTH) } }')


def iso_epoch(ts):
    """'2026-01-10T13:00:00.123Z' -> epoch seconds; None if unreadable."""
    try:
        return calendar.timegm(time.strptime(ts[:19], '%Y-%m-%dT%H:%M:%S'))
    except ValueError:
        return None


def store_context(states, lines):
    """Fill _CTX_CACHE from CTX_AWK's output: "@@<path>" then that file's lines.

    Every path named in the output is stored against its state in `states`.
    """
    found = {}       # path -> {token key: count}, or None once compacted
    models = {}      # path -> [model, effort]
    lasts = {}       # path -> epoch seconds of the last real reply
    posts = {}       # path -> tokens the last compaction says it kept
    cur = None
    for line in lines:
        if line.startswith('@@'):
            cur = line[2:]
            found.setdefault(cur, {})
            models.setdefault(cur, [None, None])
        elif cur is not None and line.startswith('LAST '):
            lasts[cur] = iso_epoch(line[5:])
        elif cur is not None and line.startswith('POST '):
            posts[cur] = int(line[5:])
        elif cur is not None and line.startswith('BRIDGE ') and cur in states:
            _LINK_CACHE[cur] = 'session_' + line[7:]
        elif cur is not None and line.startswith(('MODEL ', 'EFFORT ')):
            kind, _, val = line.partition(' ')
            models[cur][kind == 'EFFORT'] = val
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
    for p, got in found.items():
        if p in states:
            _CTX_CACHE[p] = (states[p],
                             CTX_COMPACTED if got is None else sum(got.values()))
            _AFTER_CACHE[p] = (posts[p] + CTX_FIXED_PART
                               if got is None and posts.get(p) else None)
            _MODEL_CACHE[p] = tuple(models[p])
            _LAST_CACHE[p] = lasts.get(p)


def context_tokens(states):
    """Read the context size of every transcript in `states` (path -> state)
    whose state moved since it was last read, into _CTX_CACHE.

    Read off the LAST assistant turn's usage: prompt tokens (fresh + cached)
    plus its own output is what the next turn has to carry, which is the number
    that decides whether compacting is worth it.

    Only the tail of each transcript is read — these run to tens of MB. The
    page scan already does this for the rows it was shown last time; this is
    for a row that has just come into the list.
    """
    stale = [p for p, st in states.items() if _CTX_CACHE.get(p, (None,))[0] != st]
    # Batched: one command per file, and Linux caps a single argv entry at
    # 128KB — a few hundred transcripts is enough to blow it, and the call
    # then dies with "Argument list too long" rather than degrading.
    out = []
    for i in range(0, len(stale), CTX_BATCH):
        script = '; '.join(
            f'echo "@@{p}"; tail -c {CTX_TAIL_BYTES} "{p}" 2>/dev/null | awk \'{CTX_AWK}\''
            for p in stale[i:i + CTX_BATCH]
        )
        out.append(docker_exec('sh', '-c', script, timeout=60).stdout)
    store_context(states, ''.join(out).splitlines())


_LIST_CACHE = {'at': 0.0, 'value': None, 'viewed': 0.0}
_LIST_LOCK = threading.Lock()   # held for the whole of a list_sessions() run
_LIST_WAKE = threading.Event()
LIST_EVERY = 1.0        # how old the list may be while someone has the page open
LIST_IDLE_EVERY = 10.0  # ...and while nobody does
LIST_WATCHED = 30.0     # the page polls every 5s, so this means "still open"


def list_sessions_cached():
    """The session list, answered at once from the copy _list_loop keeps fresh.

    A refresh takes ~0.1 s when the VPS is quiet, but every part of it runs
    through docker exec into a container that is often busy building: with
    two builds going, an empty docker exec alone took 0.7 s and the page took
    1-2.7 s to load. Answering from a copy kept at most a second old makes the
    page fast however busy the VPS is. The copy is only computed here when
    there is none: at start-up, and after a launch drops it so the new row
    shows on the very next poll.
    """
    _LIST_CACHE['viewed'] = time.time()
    if not _LIST_WAKE.is_set():
        _LIST_WAKE.set()            # the loop may be in its idle 10s wait
    value = _LIST_CACHE['value']
    if value is not None:
        return value
    with _LIST_LOCK:
        if _LIST_CACHE['value'] is None:
            _LIST_CACHE['value'] = list_sessions()
            _LIST_CACHE['at'] = time.time()
        return _LIST_CACHE['value']


def _list_loop():
    """Keep the list's copy fresh: every second while the page is open, every
    ten seconds otherwise. Each refresh costs ~0.1 s of CPU, so refreshing
    every second around the clock would keep 2.5% of the VPS busy for nobody;
    a request wakes the loop at once, and the page asks again a second after
    it opens to pick up the fresh copy."""
    while True:
        started = time.time()
        try:
            with _LIST_LOCK:
                _LIST_CACHE['value'] = list_sessions()
                _LIST_CACHE['at'] = time.time()
        except Exception as e:
            log(f'list refresh failed: {e!r}')
        # Cleared before "watched" is decided, so a request arriving from here
        # on either counts as watching or wakes the wait below.
        _LIST_WAKE.clear()
        watched = time.time() - _LIST_CACHE['viewed'] < LIST_WATCHED
        wait = (LIST_EVERY if watched else LIST_IDLE_EVERY) - (time.time() - started)
        if wait > 0:
            if watched:
                time.sleep(wait)
            else:
                _LIST_WAKE.wait(wait)


_TITLE_CACHE = {}        # transcript path -> (state, [(title, session_id), ...])
_CTX_WANTED = set()      # transcripts of the rows the last list showed

# The page scan's awk. Its input is what the server already knows, then the
# transcript listing: "K <state> <path>" for each file whose titles are held,
# "X <state> <path>" for each context size held, "W <path>" for each row whose
# context is wanted, then "=FIND" and find's "<mtime> <size> <path>" lines, the
# first two fields being a file's state. It passes the listing on as "L" lines
# and names what has to be read again: "T" titles, "C" context sizes.
SCAN_AWK = (
    '/^=FIND$/ { f = 1; next } '
    '!f { t = substr($0, 1, 1); r = substr($0, 3); '
    'if (t == "K") k[r] = 1; else if (t == "X") x[r] = 1; else if (t == "W") w[r] = 1; '
    'next } '
    '{ print "L " $0; p = $0; sub(/^[^ ]+ [^ ]+ /, "", p); '
    'if (!($0 in k)) print "T " p; '
    'if ((p in w) && !($0 in x)) print "C " p }'
)


def scan():
    """Everything one page refresh needs from the container, in ONE docker exec:
    the transcript listing, the titles and context sizes of the transcripts
    that changed, and what is running. Returns ({path: (mtime, state)}, live),
    with the titles and context sizes left in _TITLE_CACHE and _CTX_CACHE.

    Each docker exec costs ~0.07 s before it does anything, and a refresh used
    to make three or four of them. The listing decides what needs reading, so
    the comparison against what is already held happens in the container too:
    the server sends what it knows on stdin and gets back only what changed.

    Titles: grepping every transcript took 0.4-1.3 s per refresh, and 5-30 s
    when the VPS was busy: over a gigabyte read to find a few hundred short lines. A
    title only changes when its transcript is written, so each file's titles
    are kept against its mtime and size (its state) and only files whose state
    moved are read again. Context: only the tail of each transcript is read,
    and only for the rows the list showed last time (there are hundreds of
    transcripts but only the named ones are rows) — list_sessions reads any row new to the list.
    A scan that does not run to the end updates nothing it held, so a failed
    read keeps what was known rather than emptying the list.
    """
    feed = ''.join(
        [f'K {st} {p}\n' for p, (st, _) in _TITLE_CACHE.items()]
        + [f'X {st} {p}\n' for p, (st, _) in _CTX_CACHE.items()]
        + [f'W {p}\n' for p in _CTX_WANTED])
    script = (
        '{ cat; echo =FIND; '
        f"find {PROJECT_DIR} -maxdepth 1 -name '*.jsonl' -printf '%T@ %s %p\\n'; }} "
        f"| awk '{SCAN_AWK}' > \"$T\"; "
        "echo ===LS; sed -n 's/^L //p' \"$T\"; "
        # -H even for a single file, so every line says which file it is from
        "echo ===TITLES; sed -n 's/^T //p' \"$T\" | tr '\\n' '\\0' "
        "| xargs -0 -r grep -H '\"type\":\"custom-title\"' 2>/dev/null; "
        "echo ===CTX; sed -n 's/^C //p' \"$T\" | while IFS= read -r p; do "
        f'echo "@@$p"; tail -c {CTX_TAIL_BYTES} "$p" 2>/dev/null | awk \'{CTX_AWK}\'; done; '
        f'{LIVE_SCRIPT}; echo ===DONE'
    )
    r = docker_exec('sh', '-c', f'T=$(mktemp) || exit 1; trap \'rm -f "$T"\' EXIT; {script}',
                    timeout=60, input=feed)
    parts = {'LS': [], 'TITLES': [], 'CTX': [], 'LIVE': []}
    sec, done = None, False
    for line in r.stdout.splitlines():
        if line in ('===LS', '===TITLES', '===CTX'):
            sec = line[3:]
            continue
        if line == '===REG':
            sec = 'LIVE'
        elif line == '===DONE':
            sec, done = None, True
            continue
        if sec:
            parts[sec].append(line)

    stats = {}
    for line in parts['LS']:
        mtime_str, _, rest = line.partition(' ')
        size_str, _, path = rest.partition(' ')
        try:
            stats[path] = (float(mtime_str), f'{mtime_str} {size_str}')
        except ValueError:
            pass
    if not done:
        log(f'page scan did not finish: {(r.stderr or "no end marker").strip()[:120]}')
        return stats, {}

    states = {p: st for p, (_, st) in stats.items()}
    rows = {}
    for row in parts['TITLES']:
        path, sep, line = row.partition(':')
        if not sep or '"type":"custom-title"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        title, session_id = obj.get('customTitle'), obj.get('sessionId')
        if title and session_id:
            rows.setdefault(path, []).append((title, session_id))
    for p, st in states.items():
        if _TITLE_CACHE.get(p, (None,))[0] != st:
            _TITLE_CACHE[p] = (st, rows.get(p, []))
    store_context(states, parts['CTX'])
    for cache in (_TITLE_CACHE, _CTX_CACHE, _AFTER_CACHE, _MODEL_CACHE, _LAST_CACHE):
        for p in [p for p in cache if p not in states]:   # transcript went away
            del cache[p]
    return stats, parse_live(parts['LIVE'])


# The words Claude uses for a session that is waiting on your answer or permission.
ASKING_STATES = frozenset({'waiting', 'needs_input', 'requires_action', 'blocked'})


# Every named session is listed: the page folds those over a week old under
# "Older", and search finds any of them. It used to stop at 30,
# which left the older named sessions out of reach from the phone, search
# included, although their history is kept a year. A transcript's context is
# read once and kept until the file changes, so old rows cost one read each.
LIST_LIMIT = 200


def list_sessions(limit=LIST_LIMIT):
    """Every session that has been /rename'd, newest first, plus anything
    running that never was.

    The titles come from the `custom-title` record each renamed session writes
    into its own transcript — which is also the only name->id index there is,
    now that nothing drives the TUI's own session picker. See scan()
    for how they are read without going through every transcript each time.
    """
    global _CTX_WANTED
    stats, live = scan()
    mtimes = {p: st[0] for p, st in stats.items()}
    # When each session was last really used: its last reply where the tail
    # has been read (every row shown so far), else the file's own time. The
    # file time alone moved with every hourly compaction, which reordered the
    # stopped sessions and misdated them. A row new to the list is read below,
    # after the cut, and takes its true place on the next refresh.
    used = {p: _LAST_CACHE.get(p) or mt for p, mt in mtimes.items()}
    found = [(p, title, sid) for p, (_, rows) in _TITLE_CACHE.items()
             for title, sid in rows]

    # Dedupe by session id, keyed to the newest file carrying it: the last
    # custom-title line wins within a file (a session can be renamed more than
    # once), and the newest file wins across duplicates — a stray copy of a
    # transcript shares the same sessionId and would show as a phantom row.
    titles = {}      # session_id -> (title, path)
    best_mtime = {}  # session_id -> mtime of the file the title came from
    for path, title, session_id in found:
        mt = mtimes.get(path, 0)
        if session_id not in best_mtime or mt >= best_mtime[session_id]:
            best_mtime[session_id] = mt
            titles[session_id] = (title, path)

    out = []
    for session_id, (title, path) in titles.items():
        entry = live.get(session_id)
        # A headless compaction is not the session running: the session stays a
        # stopped row in its place, marked as compacting, until it is done.
        compacting = session_id in _COMPACTING or bool((entry or {}).get('compacting'))
        if compacting:
            entry = None
        # A rename from inside a session updates the registry but does not write
        # a new customTitle to the transcript, so the transcript title goes stale
        # the moment anyone renames. For something that is running, the registry
        # is the live answer and wins; for a dead one the transcript is all there
        # is. Showing the old name made a session look like a leftover of one the
        # user thought they had closed.
        out.append({
            'title': (entry or {}).get('name') or title,
            'session_id': session_id,
            'mtime': used.get(path, 0),
            'live': entry is not None,
            'status': (entry or {}).get('status', ''),
            'bridged': (entry or {}).get('bridged', False),
            'bridge_id': (entry or {}).get('bridge_id', ''),
            'started': (entry or {}).get('started', 0),
            'rss_mb': (entry or {}).get('rss_mb', 0),
            'helper': (entry or {}).get('helper', False),
            'commands': (entry or {}).get('commands', 0),
            'compacting': compacting,
            'waiting': (entry or {}).get('waiting'),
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
            'mtime': used.get(f'{PROJECT_DIR}/{session_id}.jsonl', 0),
            'live': True,
            'status': entry.get('status', ''),
            'bridged': entry.get('bridged', False),
            'bridge_id': entry.get('bridge_id', ''),
            'started': entry.get('started', 0),
            'rss_mb': entry.get('rss_mb', 0),
            'helper': entry.get('helper', False),
            'commands': entry.get('commands', 0),
            'waiting': entry.get('waiting'),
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
    now = time.time()
    for s in out:
        s['starting'] = starting(s['session_id']) or (
            s['live'] and not s['started'] and not s['helper']
            and now - _JUST_UP.get(s['session_id'], 0) < JUST_UP_GRACE)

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
    # Live rows are newest-started first, and nothing else. A resume starts a new process,
    # so the session you just started or resumed is on top, and stays there while
    # it starts because starting rows sort first. Busy, idle or asking does not
    # move a card: it used to, and cards kept changing places as sessions went
    # idle. The card's status chip says which it is.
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

    # Context only for the rows that survived: there are hundreds of
    # transcripts here but only the named ones are rows, and each read tails a
    # multi-MB file.
    # scan() read the ones the last list showed; a row new to the list (a new
    # session, or one moved up) is read here, in a second exec.
    paths = {s['session_id']: f'{PROJECT_DIR}/{s["session_id"]}.jsonl' for s in out}
    _CTX_WANTED = set(paths.values())
    new_rows = {p: stats[p][1] for p in _CTX_WANTED
                if p in stats and _CTX_CACHE.get(p, (None,))[0] != stats[p][1]}
    if new_rows:
        context_tokens(new_rows)
    for s in out:
        s['ctx'] = _CTX_CACHE.get(paths[s['session_id']], (None, 0))[1]
        s['ctx_after'] = _AFTER_CACHE.get(paths[s['session_id']])
        s['model'], s['effort'] = _MODEL_CACHE.get(paths[s['session_id']], (None, None))
        s['mtime'] = _LAST_CACHE.get(paths[s['session_id']]) or s['mtime']
        s['link_id'] = s['bridge_id'] or _LINK_CACHE.get(paths[s['session_id']], '')
        s['error'] = launch_error(s['session_id'])
        s['limit_until'] = _LIMIT_WAITS.get(s['session_id'])
        s['ctx_max'] = window_for(s.get('title'))
        s['compacts_hour'] = (recent_compactions(paths[s['session_id']])
                              if s.get('live') and not s.get('helper') else None)
    return out


# ------------------------------------------------------------------ resume --

_LAUNCHES = {}           # launch key -> {'started': ts, 'error': str|None}
# How often a launch watcher looks for the session it started. Claude is up and
# bridged ~2.5 s after the launch; at 3 s a tick the page went on saying
# "Starting" for up to 3 s after that. Each look is one docker exec, ~0.1 s.
LAUNCH_TICK = 1
_LAUNCH_TITLES = {}      # launch key -> the name to show in an alert
# Session id -> when its resume was first seen running. The process shows up a
# few seconds before it writes its registry file, and in between it is live with
# no start time, status or bridge; without this the card flashed Stop for that
# moment and then went back to Starting.
_JUST_UP = {}
JUST_UP_GRACE = 30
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
        time.sleep(LAUNCH_TICK)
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
        time.sleep(LAUNCH_TICK)
        if session_id in live_sessions():
            with _LAUNCH_LOCK:
                _LAUNCHES.pop(session_id, None)
                _JUST_UP[session_id] = time.time()
                for k in [k for k, t in _JUST_UP.items() if time.time() - t > JUST_UP_GRACE]:
                    del _JUST_UP[k]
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


def saved_title(session_id):
    """The name `session_id` was last given, from its transcript, or ''.

    The last custom-title line in a file wins, and the newest file wins across
    copies, the same rule list_sessions() uses. Scans once if the cache has
    nothing yet (no page load since the server started).
    """
    def look():
        best, best_mt = '', -1.0
        for state, rows in list(_TITLE_CACHE.values()):
            names = [t for t, sid in rows if sid == session_id]
            if not names:
                continue
            try:
                mt = float(str(state).split(' ', 1)[0])
            except ValueError:
                mt = 0.0
            if mt >= best_mt:
                best, best_mt = names[-1], mt
        return best
    found = look()
    if not found:
        try:
            scan()
        except Exception as e:
            log(f'saved_title: scan failed: {e!r}')
        found = look()
    return found


def resume(session_id, title, prompt=None):
    """Bring a session up, bridged to the Claude app. Returns (ok, message).

    `prompt`, if given, is sent as the session's first message once it is up.
    With no `title` the session keeps the name it already had: the fallback
    below used to be the id's first 8 characters, and launching with that as
    --name renamed the session for good (a session became its short id, when
    another session woke it through /api/resume with only the id).
    """
    if not SESSION_ID_RE.match(session_id or ''):
        return False, 'Not a session id.'
    if not title:
        title = saved_title(session_id)
    running = live_sessions().get(session_id)
    if running and running.get('compacting'):
        return False, 'It is being compacted and comes back by itself in a few minutes.'
    if running:
        return False, 'That session is already running.'
    if session_id in _COMPACTING:
        return False, 'It is being compacted and comes back by itself in a few minutes.'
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
    err = launch(session_id, title or session_id[:8], prompt=prompt)
    if err:
        with _LAUNCH_LOCK:
            _LAUNCHES[session_id]['error'] = err
        log(f'resume of {session_id} failed to start: {err}')
        return False, err
    threading.Thread(target=_watch_launch,
                     args=(session_id, title or session_id[:8]),
                     daemon=True).start()
    return True, 'Starting…'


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
        time.sleep(LAUNCH_TICK)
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
    # Short enough for the message between the corner tiles; the card at the top of
    # the list has the whole name and says when it is ready.
    return True, f'Starting “{title if len(title) <= 32 else title[:31].rstrip() + "…"}”'


# ------------------------------------------------------- limit auto-resume --

# A session that hits the plan's usage limit stops mid-task and sits idle until
# someone types into it after the limit resets — which at 3am is nobody. This
# picks those sessions up by itself: once the reset time has passed, a live
# session whose last turn is still the limit error is restarted with "continue"
# as its opening message. A restart, not typing into it, because typing into a
# running TUI is the scraping this server gave up (see the top of the file);
# `claude --resume <id> -- continue` sends the message itself the moment the
# session is back, still bridged to the Claude app under the same name.
#
# A restart of the VPS or the workspace does not lose them. Every session seen
# waiting is written down with the time it was last seen running, and one that
# is gone when the workspace comes back up — the container started after that
# time — is resumed the same way at the reset. One that went away while the
# workspace stayed up was stopped by someone (Stop, or /exit from inside), and
# bringing it back is theirs to decide.
LIMIT_CHECK_EVERY = 60
LIMIT_GRACE = 60            # past the reset before trying; clocks are not exact
LIMIT_RETRY = 3600          # when the error gives no usable reset time
LIMIT_COMMAND_WAIT = 1800   # how long running commands may hold a restart back
LIMIT_TAIL_BYTES = 300_000
LIMIT_PROMPT = 'continue'
_LIMIT_WAITS = {}           # session_id -> when it will be continued
_LIMIT_DONE = {}            # session_id -> uuid of the limit error acted on
_LIMIT_CACHE = {}           # transcript path -> (mtime, (uuid, resets_at) or None)
LIMIT_FILE = os.environ.get('LIMIT_FILE', '/opt/session-controller/limit-waits.json')
LIMIT_GONE = 120            # gone this long with the workspace up = stopped on purpose
LIMIT_GIVE_UP = 24 * 3600   # past the reset; a session not back by then is left
# session_id -> {uuid, due, title, seen[, gone]}. On disk, because a reboot is
# exactly when the memory of who was waiting would otherwise go.
_LIMIT_SAVED = {}
_LIMIT_LOCK = threading.Lock()
_FORGOTTEN = set()          # stopped during the current pass


def _save_limit_waits():
    try:
        tmp = LIMIT_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(_LIMIT_SAVED, f)
        os.replace(tmp, LIMIT_FILE)
    except OSError as e:
        log(f'could not save {LIMIT_FILE}: {e!r}')


def _load_limit_waits():
    try:
        with open(LIMIT_FILE) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return
    if isinstance(d, dict):
        _LIMIT_SAVED.update({k: v for k, v in d.items() if isinstance(v, dict)})


def forget_limit_wait(session_id):
    """A session someone stopped stays stopped, limit or not."""
    with _LIMIT_LOCK:
        _FORGOTTEN.add(session_id)
        _LIMIT_WAITS.pop(session_id, None)
        if _LIMIT_SAVED.pop(session_id, None) is not None:
            _save_limit_waits()


def container_started():
    """When the workspace container last started; None while it is not running."""
    try:
        r = subprocess.run(['docker', 'inspect', '-f',
                            '{{.State.Running}} {{.State.StartedAt}}', CONTAINER],
                           capture_output=True, text=True, timeout=15)
        running, _, started = r.stdout.strip().partition(' ')
        if r.returncode != 0 or running != 'true':
            return None
        return calendar.timegm(time.strptime(started[:19], '%Y-%m-%dT%H:%M:%S'))
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None


def limit_stop(lines):
    """(uuid, resets_at) if the last turn in these transcript lines is a
    usage-limit error, else None.

    The error is a placeholder assistant record claude writes in place of a
    reply, flagged `isApiErrorMessage` with error `rate_limit`, and its
    `quotaLimits.resetsAt` is the exact reset time — the same moment the text
    ("resets 3pm (UTC)") rounds for display. Meta and side-chain records are
    skipped: they are written around a turn, not by one, and anything real the
    session did after the error (a message typed in, a compaction) is a user or
    assistant record that ends the match.

    A background task's report arriving after the error is not one of those: it
    lands as a user record, but the turn it starts hits the same limit and
    writes nothing, so the session sits there stuck with the report last (a
    research helper finishing after the weekly limit).
    """
    last = None
    for line in lines:
        if '"type":"user"' not in line and '"type":"assistant"' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue           # the first line of a tail is usually cut short
        if d.get('type') in ('user', 'assistant') and not d.get('isMeta') \
                and not d.get('isSidechain'):
            if last and last.get('error') == 'rate_limit' and _task_report(d):
                continue
            last = d
    if not last or not last.get('isApiErrorMessage') or last.get('error') != 'rate_limit':
        return None
    resets_at = (last.get('quotaLimits') or {}).get('resetsAt')
    try:
        stamp = calendar.timegm(time.strptime(last['timestamp'][:19], '%Y-%m-%dT%H:%M:%S'))
    except (KeyError, TypeError, ValueError):
        stamp = time.time()
    # A reset time that is missing, or not after the error itself, would have
    # the session restarted straight back into the same error every minute.
    if not isinstance(resets_at, (int, float)) or resets_at <= stamp:
        resets_at = stamp + LIMIT_RETRY
    return last.get('uuid') or last['timestamp'], float(resets_at)


def _task_report(record):
    """True for the user record a finished background task (a helper, a
    command left running) leaves in the conversation, as opposed to a message
    someone typed."""
    if record.get('type') != 'user':
        return False
    content = (record.get('message') or {}).get('content')
    if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict):
        content = content[0].get('text')
    return isinstance(content, str) and content.lstrip().startswith('<task-notification>')


def _limit_stops(ids):
    """session_id -> (uuid, resets_at) for each of these sessions stuck on the
    limit. None when the transcripts could not be read — not the same as
    nobody waiting, and taking it for that would forget who was."""
    paths = {f'{PROJECT_DIR}/{sid}.jsonl': sid for sid in ids}
    if not paths:
        return {}
    every = jsonl_mtimes()
    if not every:
        return None            # there are hundreds; none means the read failed
    mtimes = {p: mt for p, mt in every.items() if p in paths}
    stale = [p for p, mt in mtimes.items() if _LIMIT_CACHE.get(p, (None,))[0] != mt]
    if stale:
        script = '; '.join(
            f'echo "@@{p}"; tail -c {LIMIT_TAIL_BYTES} "{p}" 2>/dev/null'
            f' | grep -a \'"type":"\\(user\\|assistant\\)"\''
            for p in stale)
        r = docker_exec('sh', '-c', script, timeout=60)
        if r.returncode != 0 and not r.stdout:
            return None
        chunks, cur = {}, None
        for line in r.stdout.splitlines():
            if line.startswith('@@'):
                cur = line[2:]
                chunks[cur] = []
            elif cur:
                chunks[cur].append(line)
        for p in stale:
            _LIMIT_CACHE[p] = (mtimes[p], limit_stop(chunks.get(p, [])))
    for p in [p for p in _LIMIT_CACHE if p not in mtimes]:
        del _LIMIT_CACHE[p]
    return {paths[p]: hit for p, (_, hit) in _LIMIT_CACHE.items() if hit}


def restart_session(session_id, title, prompt, why, compact_over=None):
    """Stop the session, wait for it to be gone, and bring it back, sending
    `prompt` (if any) as its first message. With `compact_over` set, a session
    whose context is bigger than that is compacted while it is down."""
    # The registry has no name for a session that was never renamed in this
    # run; the transcript's title is the one to keep, or the resume renames it.
    title = title or next((r['title'] for r in list_sessions_cached()
                           if r['session_id'] == session_id), '')
    with _RESTART_LOCK:
        if session_id in _RESTARTING:
            log(f'{why}: {session_id} is already being restarted')
            return
        _RESTARTING.add(session_id)
    try:
        _restart(session_id, title, prompt, why, compact_over)
    finally:
        with _RESTART_LOCK:
            _RESTARTING.discard(session_id)
        clear_pause(session_id)
        with _LIST_LOCK:
            _LIST_CACHE['value'] = None


_RESTARTING = set()
_RESTART_LOCK = threading.Lock()
RESTART_RETRY_FOR = 1800      # how long a stopped session keeps being brought back


def context_now(session_id):
    """The session's context size read from its transcript right now (the
    page's copy is only as fresh as the last time someone looked);
    CTX_COMPACTED if it has compacted since its last turn."""
    path = f'{PROJECT_DIR}/{session_id}.jsonl'
    context_tokens({path: f'now {time.time()}'})
    return _CTX_CACHE.get(path, (None, 0))[1]


# The hourly sweep's lock (compact-idle-sessions.py). Holding it keeps that
# sweep off this transcript while it is compacted here, and this off whichever
# one the sweep is compacting.
COMPACT_LOCK = os.environ.get('COMPACT_LOCK', CLAUDE_DIR + '/shared/.distil-state/compact-routine.lock')
COMPACT_LOCK_WAIT = 300
COMPACT_CWD = HOME_DIR
COMPACT_TIMEOUT = 1800        # a 700k session takes ~4 minutes; allow for far worse
_COMPACTING = set()           # session ids being compacted here right now


def compact_stopped(session_id, why):
    """Compact a STOPPED session headlessly, the way the hourly sweep does.
    Returns True if it compacted. A second claude on a live transcript is the
    one destructive outcome, so a session that is running is never touched,
    and resume() refuses one that is in here."""
    blocked = memory_gate()
    if blocked:
        log(f'{why}: not compacting {session_id} first: {blocked}')
        return False
    with _RESTART_LOCK:
        if session_id in _COMPACTING:
            return False
        _COMPACTING.add(session_id)
    try:
        if session_id in live_sessions():
            log(f'{why}: {session_id} is running again; not compacting it')
            return False
        t0 = time.time()
        # DISABLE_AUTOUPDATER: a background claude that updates itself swaps the
        # shared binary under every other session. cwd /home/coder: --resume
        # finds the id only inside the project it belongs to.
        r = docker_exec('sh', '-c', 'cd "$1" && DISABLE_AUTOUPDATER=1 '
                        'exec flock -w "$2" "$3" "$4" --resume "$5" -p /compact',
                        'sh', COMPACT_CWD, str(COMPACT_LOCK_WAIT), COMPACT_LOCK,
                        claude_binary(), session_id, timeout=COMPACT_TIMEOUT)
        if r.returncode != 0:
            log(f'{why}: compacting {session_id} failed (exit {r.returncode}): '
                f'{(r.stderr or r.stdout or "").strip()[:160]}')
            return False
        log(f'{why}: compacted {session_id} in {time.time() - t0:.0f}s')
        return True
    finally:
        with _RESTART_LOCK:
            _COMPACTING.discard(session_id)


def _restart(session_id, title, prompt, why, compact_over=None):
    log(f'{why}: restarting {session_id} ({title!r})')
    ok, message = stop(session_id)
    if not ok:
        log(f'{why}: could not stop {session_id}: {message}')
        return
    deadline = time.time() + 30
    while session_id in live_sessions():
        if time.time() > deadline:
            log(f'{why}: {session_id} did not stop; leaving it')
            return
        time.sleep(1.5)
    if compact_over:
        tokens = context_now(session_id)
        if tokens > compact_over:
            log(f'{why}: {session_id} carries {tokens // 1000}k, over '
                f'{compact_over // 1000}k; compacting it before it comes back')
            compact_stopped(session_id, why)
    # Once stopped it must come back: a refusal (a moment's memory squeeze, a
    # launch that failed) is retried for half an hour rather than leaving the
    # session down until someone notices.
    give_up, wait = time.time() + RESTART_RETRY_FOR, 5
    while True:
        ok, message = resume(session_id, title, prompt=prompt)
        if ok or message in ('That session is already running.', 'Already starting.'):
            if ok and prompt == CONTINUE_HIDDEN and carried_on(session_id) is False:
                log(f'{why}: {session_id} did not carry on by itself; restarting it with a message')
                _restart(session_id, title, CTX_RAISE_PROMPT, why)
            return
        if time.time() + wait > give_up:
            log(f'{why}: resume of {session_id} refused for good: {message}')
            return
        log(f'{why}: resume of {session_id} refused ({message}); again in {wait}s')
        time.sleep(wait)
        wait = min(wait * 2, 120)


def carried_on(session_id):
    """After a hidden continue: True once the session works, False if it came up
    and sat idle for CARRY_ON_WAIT, None if it is not running at all (stopped by
    hand, or a launch that failed, which its own watcher handles)."""
    deadline = time.time() + CARRY_ON_WAIT
    entry = None
    while time.time() < deadline:
        entry = live_sessions().get(session_id)
        if entry and (entry.get('status') == 'busy' or entry.get('commands')):
            return True
        time.sleep(2)
    return False if entry else None


def _continue_after_limit(session_id, title):
    """Stop the session, wait for it to be gone, and bring it back saying "continue"."""
    restart_session(session_id, title, LIMIT_PROMPT, 'limit reset')


def limit_check(now=None):
    """One pass: note who is waiting on the limit, and continue whoever is due."""
    global _LIMIT_WAITS
    now = now or time.time()
    booted = container_started()
    if booted is None:
        return      # workspace down: nothing can be read or started, nor forgotten
    live = live_sessions()
    with _LIMIT_LOCK:
        saved = {k: dict(v) for k, v in _LIMIT_SAVED.items()}
    ids = {sid for sid, e in live.items() if not e.get('helper')} | set(saved)
    stops = _limit_stops(ids)
    if stops is None:
        return
    waits = {}
    for session_id in ids:
        rec, entry = saved.get(session_id), live.get(session_id)
        hit = stops.get(session_id)
        if not hit or _LIMIT_DONE.get(session_id) == hit[0]:
            # Moving again (continued, by hand or by this), or never stuck.
            saved.pop(session_id, None)
            continue
        uuid, resets_at = hit
        due = resets_at + LIMIT_GRACE
        if entry:
            saved[session_id] = {'uuid': uuid, 'due': due, 'seen': now,
                                 'title': entry.get('name') or (rec or {}).get('title', '')}
            waits[session_id] = due
            if now < due or entry.get('status') == 'busy':
                continue
            # A command still running (a deploy waiter, a build) would be killed
            # by the restart. Give it a while to finish; past that, the session
            # has been stuck long enough that carrying on matters more.
            if entry.get('commands') and now < due + LIMIT_COMMAND_WAIT:
                continue
            _LIMIT_DONE[session_id] = uuid
            saved.pop(session_id)
            waits.pop(session_id)
            threading.Thread(target=_continue_after_limit,
                             args=(session_id,
                                   entry.get('name') or (rec or {}).get('title', '')),
                             daemon=True).start()
            continue
        # Not running. Brought back only if a restart of the workspace is what
        # took it: the container has started since it was last seen waiting.
        if rec.get('uuid') != uuid or now > due + LIMIT_GIVE_UP:
            saved.pop(session_id)
            continue
        if booted <= rec.get('seen', 0):
            # Gone with the workspace still up. Not decided on one look: while
            # the VPS shuts down, sessions die a moment before the container
            # stops, and that moment must not read as someone stopping them.
            rec.setdefault('gone', now)
            if now - rec['gone'] > LIMIT_GONE:
                saved.pop(session_id)
            continue
        waits[session_id] = due
        if now < due or starting(session_id):
            continue
        log(f'limit reset: bringing back {session_id} after a restart')
        ok, message = resume(session_id, rec.get('title') or '', prompt=LIMIT_PROMPT)
        if ok:
            _LIMIT_DONE[session_id] = uuid
            saved.pop(session_id)
            waits.pop(session_id)
        else:
            log(f'limit reset: resume of {session_id} refused, will retry: {message}')
    with _LIMIT_LOCK:
        # A Stop pressed during this pass wins over this pass's older copy.
        _LIMIT_SAVED.clear()
        _LIMIT_SAVED.update({k: v for k, v in saved.items() if k not in _FORGOTTEN})
        _LIMIT_WAITS = {k: v for k, v in waits.items() if k not in _FORGOTTEN}
        _FORGOTTEN.clear()
        _save_limit_waits()


def _limit_loop():
    while True:
        try:
            limit_check()
        except Exception as e:     # one bad pass must not end the watcher
            log(f'limit check failed: {e!r}')
        time.sleep(LIMIT_CHECK_EVERY)


# ------------------------------------------------------------ plan usage --

# How much of the Claude plan is used, for the strip above the list. vps-health
# already reads this from Anthropic once a minute (the figures /usage shows), so
# this asks it rather than reading the account a second way: one reader, one
# set of numbers on both pages, and no second caller for Anthropic to throttle.
# Health keeps it behind the same login as this page, so the viewer's own login
# cookie is passed along; a request without one simply gets no strip.
# Health runs as two copies (a on 8200, b on 8205) and Deploy moves it between them on every
# release, writing the serving copy's port to this file (Caddy reads the same file). Asking 8200
# only lost the strip whenever copy b was serving.
HEALTH_PORT_FILE = os.environ.get('HEALTH_PORT_FILE', '/etc/caddy/slots/vps-health.port')
HEALTH_DEFAULT_PORT = 8200


def health_url(path):
    """Health's address for `path`, on whichever copy is serving now."""
    if os.environ.get('HEALTH_LIMITS_URL'):           # a fixed address, for tests
        return os.environ['HEALTH_LIMITS_URL'].rsplit('/api/', 1)[0] + path
    port = HEALTH_DEFAULT_PORT
    try:
        with open(HEALTH_PORT_FILE) as f:
            v = int(f.read().strip())
        if 1 <= v <= 65535:
            port = v
    except (OSError, ValueError):
        pass
    return f'http://127.0.0.1:{port}{path}'


_limits = {'at': 0.0, 'value': None}
_LIMITS_LOCK = threading.Lock()


def plan_limits(cookie):
    """vps-health's quota reading, or None when it can't be had.

    Cached 30 s: Health itself only refreshes once a minute, so asking more
    often would only fetch the same numbers again.
    """
    with _LIMITS_LOCK:
        if time.time() - _limits['at'] < 30 and _limits['value'] is not None:
            return _limits['value']
    if not cookie:
        return None
    req = urllib.request.Request(health_url('/api/limits'),
                                 headers={'Cookie': f'{COOKIE_NAME}={cookie}'})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            value = json.loads(r.read(64_000).decode())
    except Exception as e:
        log(f'plan limits read failed: {e!r}')
        return None
    if not isinstance(value, dict):
        return None
    with _LIMITS_LOCK:
        _limits.update(at=time.time(), value=value)
    return value


# The usage rings are defined once, in Health's usage.js, and every page that shows the plan
# limits loads that one file. This page is on another host, so it is passed through from Health
# rather than copied: one change on Health changes both pages. It is read again every 10 seconds
# (_usage_js_loop), so a release of Health is here within seconds, and the last good copy is kept
# on when Health can't be reached. The page names it with a tag of its bytes (page_now), so the
# next open runs the new ring, never the phone's copy from before (after Health's
# clock-hand ring went live, Sessions still showed the old ring).
_usage_js = {'value': None, 'changed': 0, 'failing': False}
USAGE_JS_EVERY = 10


def read_usage_js():
    """Read Health's usage.js now; the copy kept, which is the last good one if this read failed."""
    try:
        with urllib.request.urlopen(health_url('/usage.js'), timeout=5) as r:
            value = r.read(200_000)
    except Exception as e:
        if not _usage_js['failing']:          # once per outage, not every 10 seconds
            log(f'usage bar script read failed: {e!r}')
        _usage_js['failing'] = True
        return _usage_js['value']
    with _LIMITS_LOCK:
        _usage_js['failing'] = False
        if value != _usage_js['value']:
            _usage_js.update(value=value, changed=int(time.time()))
    return value


def usage_bar_js():
    """Health's usage.js as last read (read now if it never was)."""
    return _usage_js['value'] or read_usage_js()


def _usage_js_loop():
    while True:
        read_usage_js()
        time.sleep(USAGE_JS_EVERY)


# -------------------------------------------------------------------- auth --

COOKIE_NAME = 'osmosis_sso'    # shared across every site under the domain

# Who may do what (the fleet's shared contract). This service never checks the login cookie's
# signature and holds no signing key: it asks the sign-in service (osmosis-auth) who the cookie
# belongs to, so a new key restarts only the sign-in service. The answer says whether this is the
# owner, who holds every privilege, or a guest with a list of privileges. This service's privileges
# all start with "session:".
SERVICE_PREFIX = 'session'
# A loopback-only Caddy listener in front of osmosis-auth's live copy.
AUTH_ME_URL = os.environ.get('AUTH_ME_URL', 'http://127.0.0.1:8209/api/me')

# Answers are kept per cookie, by its SHA-256 and never the cookie itself. A yes or a no is reused
# for 15 s. While osmosis-auth can't be reached the last yes is reused: the owner's until the cookie
# runs out (so the owner keeps working while the sign-in service restarts), a guest's for up to
# 5 minutes after it was asked. With nothing to fall back on the answer is no, and nothing is ever
# kept past the cookie's own expiry. At most 1000 answers, the least recently used dropped first,
# and only one question per cookie at a time: others asking with the same cookie wait for it.
SIGNIN_FRESH_S = 15
GUEST_STALE_S = 300
SIGNIN_CACHE_MAX = 1000
_signins = collections.OrderedDict()
_SIGNIN_LOCK = threading.Lock()
_signin_asking = {}             # cookie key -> Event set when its question is answered
_lookup_trouble = ['']
_COOKIE_RE = re.compile(r'[A-Za-z0-9_\-]+={0,2}')


def cookie_parts(value):
    """(user, exp) read from a login cookie without checking its signature, or None when it does
    not parse or has run out. Only osmosis-auth can say whether the cookie is real; this only
    decides how long an answer about it may be kept, and refuses one that can't be good at all."""
    if not value or len(value) > 4096 or not _COOKIE_RE.fullmatch(value):
        return None
    try:
        raw = base64.urlsafe_b64decode(value + '=' * (-len(value) % 4)).decode()
        user, exp, sig = raw.rsplit(':', 2)
    except Exception:
        return None
    if not user or not sig or not re.fullmatch(r'[0-9]{1,12}', exp):
        return None
    if int(exp) <= time.time():
        return None
    return user, int(exp)


def _ask_signin(cookie):
    """What osmosis-auth says about this login cookie: (user, is_owner, privileges) when it is
    signed in, None when nobody is (401). Raises when it can't be asked or answers oddly.

    Only the login cookie is sent, no redirect is followed. 500 ms to connect, 1.5 s in all."""
    u = urlparse(AUTH_ME_URL)
    deadline = time.monotonic() + 1.5
    conn = (http.client.HTTPSConnection if u.scheme == 'https'
            else http.client.HTTPConnection)(u.hostname, u.port, timeout=0.5)
    try:
        conn.connect()
        conn.sock.settimeout(max(0.05, deadline - time.monotonic()))
        conn.request('GET', (u.path or '/') + (f'?{u.query}' if u.query else ''),
                     headers={'Cookie': f'{COOKIE_NAME}={cookie}',
                              'Accept': 'application/json'})
        resp = conn.getresponse()
        status, body = resp.status, resp.read(16_384)
        if time.monotonic() > deadline:
            raise TimeoutError('sign-in check took too long')
    finally:
        conn.close()
    if status == 401:
        return None
    if status != 200:
        raise LookupError(f'sign-in check answered {status}')
    data = json.loads(body.decode())
    if not isinstance(data, dict):
        raise ValueError('sign-in check answered something other than an object')
    user, owner, privs = data.get('user'), data.get('owner'), data.get('privileges')
    if not isinstance(user, str) or not user or not isinstance(owner, bool):
        raise ValueError('sign-in check answered without a user')
    if privs is None and owner:
        privs = []
    if not isinstance(privs, list) or not all(isinstance(p, str) for p in privs):
        raise ValueError('sign-in check answered without a privilege list')
    return user, owner, privs


def _reuse(entry, now):
    """The last yes kept for a cookie, when osmosis-auth can't be asked; else None (not signed in)."""
    if not entry or entry['good'] is None:
        return None
    if time.time() >= entry['exp']:
        return None
    if not entry['good'][1] and now - entry['good_at'] >= GUEST_STALE_S:
        return None
    return entry['good']


def signed_in(cookie):
    """(user, is_owner, privileges) for whoever this login cookie signs in, else None."""
    parts = cookie_parts(cookie)
    if parts is None:
        return None
    name, exp = parts
    key = hashlib.sha256(cookie.encode()).hexdigest()
    while True:
        with _SIGNIN_LOCK:
            e = _signins.get(key)
            now = time.monotonic()
            if e and now - e['at'] < SIGNIN_FRESH_S:
                _signins.move_to_end(key)
                return e['who']
            asking = _signin_asking.get(key)
            if asking is None:
                asking = _signin_asking[key] = threading.Event()
                break
        # Someone else is asking about this cookie right now: use their answer.
        asking.wait(2.0)
        with _SIGNIN_LOCK:
            e = _signins.get(key)
            now = time.monotonic()
            if e and now - e['at'] < SIGNIN_FRESH_S:
                return e['who']
            if not asking.is_set():
                continue                # the asker is still out: ask again in turn
            return _reuse(e, now)
    try:
        try:
            who = _ask_signin(cookie)
        except Exception as err:
            if _lookup_trouble[0] != type(err).__name__:     # a change of state only, not every poll
                _lookup_trouble[0] = type(err).__name__
                # Never the cookie: some errors (a header value refused) quote what they were given.
                why = repr(err).replace(cookie, '<cookie>')
                log(f'sign-in check failed: {why} (reusing the last yes, else not signed in)')
            with _SIGNIN_LOCK:
                return _reuse(_signins.get(key), time.monotonic())
        if _lookup_trouble[0]:
            _lookup_trouble[0] = ''
            log('sign-in check works again')
        if who is not None and who[0] != name:
            who = None                  # an answer about someone else is no answer: refused
        now = time.monotonic()
        with _SIGNIN_LOCK:
            # A no also forgets the last yes, so an outage right after it can't bring one back.
            _signins.pop(key, None)
            _signins[key] = {'at': now, 'who': who, 'exp': exp, 'good': who, 'good_at': now}
            wall = time.time()
            for k in [k for k, v in _signins.items() if v['exp'] <= wall]:
                del _signins[k]
            while len(_signins) > SIGNIN_CACHE_MAX:
                _signins.popitem(last=False)         # the least recently used
        return who
    finally:
        with _SIGNIN_LOCK:
            _signin_asking.pop(key, None)
        asking.set()


PLAIN_PRIVILEGE = re.compile(r'[a-z][a-z-]*:[a-z][a-z-]*')


def has_privilege(held, need):
    """`*` holds everything; `x:*` asks for any privilege starting with `x:`; else exact."""
    if '*' in held:
        return True
    if need.endswith(':*'):
        return any(p.startswith(need[:-1]) for p in held)
    return need in held


# The logo: two sliders with their handles at different stops — the service is a control surface,
# a small panel of things you set and reset. Each slider is a track with a gap cut around its
# handle, so the handle never sits on its own colour and still reads at 16 pixels.
#
# The favicon draws it flat with no tile behind it: deep orange on a light tab bar, bright orange on a
# dark one. The home-screen icons below are the same logo drawn as lit glass on a dark tile,
# rendered to PNG once and pasted in.
# The service's colour, written with its icons from the icon generator's one colour table and pasted in
# like them: the page's --rose is this, and the launcher reads it from /brand.css.
BRAND_CSS = '''/* session's colour, the same one its icons use. */
:root { --brand: #CB6620; --brand-ink: #CB6620; --brand-deep: #512604; --session: #CB6620; --session-ink: #CB6620; }
@media (prefers-color-scheme: light) { :root { --brand-ink: #984B18; --session-ink: #984B18; } }
'''

FAVICON = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64"><style>.i{color:#'
    'A95C20}@media (prefers-color-scheme:dark){.i{color:#D38B6B}}</style><defs/><g transform="translate(3'
    '2 32) scale(1.191) translate(-32 -32)"><g class="i" transform="translate(32 32) scale(0.74) translat'
    'e(-50 -50)" fill="currentColor"><path d="M18.25,36c0,-2.071 1.679,-3.75 3.75,-3.75h5.028c-0.344,1.19'
    '1 -0.528,2.449 -0.528,3.75c0,1.301 0.184,2.559 0.528,3.75h-5.028c-2.071,0 -3.75,-1.679 -3.75,-3.75zM'
    '78,32.25c2.071,0 3.75,1.679 3.75,3.75c0,2.071 -1.679,3.75 -3.75,3.75h-25.028c0.344,-1.191 0.528,-2.4'
    '49 0.528,-3.75c0,-1.301 -0.184,-2.559 -0.528,-3.75zM18.25,64c0,-2.071 1.679,-3.75 3.75,-3.75l25.028,'
    '0c-0.344,1.191 -0.528,2.449 -0.528,3.75c0,1.301 0.184,2.559 0.528,3.75h-25.028c-2.071,0 -3.75,-1.679'
    ' -3.75,-3.75zM78,60.25c2.071,0 3.75,1.679 3.75,3.75c0,2.071 -1.679,3.75 -3.75,3.75h-5.028c0.344,-1.1'
    '91 0.528,-2.449 0.528,-3.75c0,-1.301 -0.184,-2.559 -0.528,-3.75z"/><circle cx="40" cy="36" r="9"/><c'
    'ircle cx="60" cy="64" r="9"/></g></g></svg>')

# The page's font, baked in for the same reason as the icons: the release publishes only this file.
# Served from here, not Google, and asked for with the page, so the first frame is already drawn in it
# and no visitor's address goes to Google. Public like the icons, since the no-access page uses it too;
# its name carries the font version, so a browser may keep it for a year.
FONTS = {'/fonts/manrope-v23-latin.woff2': base64.b64decode(
    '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'
    'tYH25hrwMI4IsoEvKf0dx6pJKb9GXXO/u+kBAA=='
)}
FONT_CACHE = 'public, max-age=31536000, immutable'

# The home-screen app, as PNGs because iPhone Safari ignores an SVG favicon and a phone's home
# screen wants bitmaps. The release publishes only this file, so they are baked in rather than
# shipped beside it: the glass icon full size for the touch icon and icon-192/512, at 80% for the
# maskable one (Android crops that to a circle), and a 32px transparent favicon.png.
ICON_PNGS = {name: base64.b64decode(data) for name, data in {
  '/favicon.png': (
    'iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAYAAABzenr0AAACdUlEQVR42u2WQUhUURSGv3Pf'
    'zDhGFBpoC2OmaBWBSUSr2guhESjjqFgtbBO5DAMZFCK3ES0KksBGR11UJoG7WkVBVCAtQnGk'
    'FilkJKWOM++eFiPlmDpPjIlg/tWDe977//Pfd/9zoYgi/jHEa+Gd9uP+suXZCpaYbxz5tFQw'
    'AcMNOLYkFBPoANkDmlJIpNV/pTU+ubBTASZfgQ2EbwrSlSUHkBJB2gKSfhKL5X/fswOJltBZ'
    'Qa4qBEEnIg9mWh+2hcIrGZlCNiZylfpoPDk61BzuUuGcR8JlI/Q29CcfA/h+L0gfUCaAwgeA'
    'jDUnEN20SyOcBEYtYg16zGvXrtIH7MvZAlX9uEZlCYBaWdzqQ6q6COCIDWzL9jVcvxywrq01'
    'fl+TWus3MAfA3uBzvi1+QbJqc9mxPsc+yj47ryxupydyY9I24w56PgWD0XC9GB0WJLCui87G'
    '+ExvQXIg0RKuFqUD0cMon9XKvchgcrwYo0UUdBjlPy2hWiNcQNiPyqRr9Fa0f+ZNQQQMNYeu'
    'IXJ9XUil1UhD02rk5hUwEDlY6XM04qKlnljVTDQNTI8lWg4dFbXvNpoXCvMmtSvUOPL++1Br'
    '6KK1VDjIUsaVRDQxPZuThI5jx1Wk2ng0RcT2AGOibh0iZpPuym3wx2ngqSj1RqROAePT80BN'
    '7ixAqrZjuyqpVZrdWwq12XVVk1pjzYE/ZoFjtN21dCLi82iBAVCRF4JuohLrKC+zdTYF8hbV'
    'jBpu/LWfMBbDHJkKPwNObeDS7Ug8eXlHN6J86O7GrqjvjAj3QVdt1gVFe8xKsqNgOZC9P1aV'
    'Ukr512Dl3KW7r9PFmC3iv8BPQ6bs85nonSIAAAAASUVORK5CYII='),
  '/apple-touch-icon.png': (
    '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'
    'RU5ErkJggg=='
  ),
  '/icon-192.png': (
    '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'
  ),
  '/icon-512.png': (
    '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'
  ),
  '/icon-maskable-512.png': (
    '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'
    'SUVORK5CYII='
  ),
}.items()}

# What iOS shows while it starts the home-screen app, instead of black: the page's empty dark
# background, a plain fill at a phone's 1206x2622. The page's first frame is the same colour,
# and osmosis-start.js then settles the page's parts into place.
# Public like the icons, because the phone fetches them without the login cookie.
ICON_PNGS.update({name: base64.b64decode(data) for name, data in {
  '/startup-dark.png': (
    'iVBORw0KGgoAAAANSUhEUgAABLYAAAo+CAIAAAAd2FoqAAAyXklEQVR42uzXMQ0AAAzDsH67'
    'BqD8iW5ALBlBvqQ7AAAA8CIBAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAA'
    'ACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAA'
    'gEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAA'
    'sIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAIBFBAAAwCICAABgEQEAALCIAAAA'
    'WEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAA'
    'iwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABg'
    'EQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAACw'
    'iAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAW'
    'EQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAi'
    'AgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhE'
    'AAAALCIAAAAWEQAAAIsIAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwi'
    'AAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUE'
    'AADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgA'
    'AABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAwCICAABgEQEAALCIAAAAWEQA'
    'AAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgA'
    'AIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEA'
    'ALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsogoA'
    'AABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEA'
    'AACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIA'
    'AGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAA'
    'ACwiAAAAFhEAAACLCAAAgEVUAQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIA'
    'AAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQA'
    'AMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAA'
    'AFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiBIAAABgEQEAALCIAAAAWEQA'
    'AAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgA'
    'AIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEA'
    'ALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAA'
    'AFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAA'
    'AIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAA'
    'YBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAA'
    'LCIAAAAWEQAAAIsIAACARQQAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAA'
    'FhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADA'
    'IgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABY'
    'RAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABgEQEAALCIAAAAWEQAAAAs'
    'IgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBF'
    'BAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCI'
    'AAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYR'
    'AAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsI'
    'AACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEB'
    'AACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIA'
    'AAAWEQAAAIsIAACARQQAAMAiqgAAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYR'
    'AAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCIC'
    'AABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQA'
    'AAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQVAAAAsIgAAABYRAAAACwi'
    'AAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUE'
    'AADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgA'
    'AABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEA'
    'AACLKAEAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsI'
    'AACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEB'
    'AACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIA'
    'AAAWEQAAAIsIAACARQQAAMAiAgAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEA'
    'AACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIA'
    'AGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAA'
    'ACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAALCIAAAAWEQAAAAsIgAA'
    'ABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAA'
    'wCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAA'
    'WEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAA'
    'iwgAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACA'
    'RQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACw'
    'iAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAW'
    'EQAAAIsIAACARQQAAMAiAgAAYBEBAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACL'
    'CAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGAR'
    'AQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwi'
    'AAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACyiCgAAAFhEAAAALCIAAAAW'
    'EQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAi'
    'AgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhE'
    'AAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsI'
    'AACARVQBAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBF'
    'BAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCI'
    'AAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYR'
    'AAAAiwgAAIBFBAAAwCICAABgEQEAALCIEgAAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACL'
    'CAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGAR'
    'AQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwi'
    'AAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAWEQAAAAsIgAAABYR'
    'AAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCIC'
    'AABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQA'
    'AAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgA'
    'AIBFBAAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQA'
    'AMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAA'
    'AFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAA'
    'AIsIAACARQQAAMAiAgAAYBEBAACwiAAAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAA'
    'gEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAA'
    'sIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAA'
    'FhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAAAsIgAAABYRAAAA'
    'iwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABg'
    'EQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAs'
    'IgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBF'
    'BAAAwCKqAAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADA'
    'IgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABY'
    'RAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACL'
    'CAAAgEUEAADAIgIAAGARAQAAsIgAAABYRBUAAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACA'
    'RQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACw'
    'iAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAW'
    'EQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsoAQAAABYRAAAA'
    'iwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABg'
    'EQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAs'
    'IgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBF'
    'BAAAwCICAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAi'
    'AgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhE'
    'AAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsI'
    'AACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUE'
    'AADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgA'
    'AABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEA'
    'AACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAABYRAAAAiwgA'
    'AIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEA'
    'ALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgBw'
    '7NcxCQAAAMCg/q0tIphg36rqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWs'
    'qqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJW'
    'VVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSq'
    'qqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hV'
    'VdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFXKGqqqqLWFVV1UWs'
    'qqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohV'
    'VVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7Gq'
    'qqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZV'
    'VXURq6qquogrVFVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGr'
    'qqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJV'
    'VVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayq'
    'quoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXcYKqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJW'
    'VVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSq'
    'qqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hV'
    'VdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqqqotYVVXVRayq'
    'quoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVV'
    'VV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqq'
    'qotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVV'
    'dRGrqqq6iFVVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qq'
    'uohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVV'
    'F7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrq'
    'IlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1'
    'EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqou'
    'YlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVF'
    'rKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVXVRayqquoi'
    'VlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3E'
    'qqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotY'
    'VVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGr'
    'qqq6iFVVVV3EFaqqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqI'
    'VVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRex'
    'qqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJW'
    'VVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi7hCVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXUR'
    'q6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5i'
    'VVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWs'
    'qqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURJ6iqquoi'
    'VlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3E'
    'qqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotY'
    'VVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGr'
    'qqq6iFVVVV3EqqqquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohV'
    'VVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7Gq'
    'qqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZV'
    'VXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVVVRexqqqqi1hVVdVFrKqq6iJWVVV1Eauq'
    'qrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVV'
    'VRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq'
    '6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqquoiVlVV'
    'dRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3Eqqqq'
    'LmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXV'
    'RayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6'
    'iFVVVV3EqqqqLmJVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVd'
    'xKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqL'
    'WFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXUR'
    'q6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UVcoaqqqotYVVXVRayqquoiVlVVdRGrqqq6'
    'iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUX'
    'saqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoi'
    'VlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iCtUVVV1'
    'EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqou'
    'YlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVF'
    'rKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqI'
    'VVVVXcSqqqouYlVVVRdxgqqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVd'
    'xKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqL'
    'WFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXUR'
    'q6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqI'
    'VVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRex'
    'qqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJW'
    'VVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVdRGr'
    'qqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJV'
    'VVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayq'
    'quoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVV'
    'VV3EqqqqLmJVVVUXsaqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqq'
    'qi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV'
    '1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qq'
    'uohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVdVFrKqq6iJWVVV1EauqqrqIVVVV'
    'XcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqq'
    'i1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1'
    'EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcQVqqqq'
    'uohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVV'
    'F7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrq'
    'IlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVd'
    'xKqqqi5iVVVVF7GqqqqLuEJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3Eqqqq'
    'LmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXV'
    'RayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6'
    'iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdREnqKqq6iJWVVV1EauqqrqIVVVV'
    'XcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqq'
    'i1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1'
    'EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqq6'
    'iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUX'
    'saqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoi'
    'VlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3E'
    'qqqqLmJVVVUXsaqqqotYVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5i'
    'VVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWs'
    'qqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohV'
    'VVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qq6iJWVVV1EauqqrqIVVVVXcSq'
    'qqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hV'
    'VdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1Eauq'
    'qrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVV'
    'VV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqq'
    'qotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVV'
    'dRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3Eqqqq'
    'LmJVVVUXsaqqqotYVVXVRVyhqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVV'
    'VRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq'
    '6iJWVVV1EauqqrqIVVVVXcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIVVVV'
    'XcSqqqouYlVVVRexqqqqi1hVVdVFrKqq6iJWVVV1EauqqrqIK1RVVXURq6qquohVVVVdxKqq'
    'qi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV'
    '1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qq'
    'uohVVVVdxKqqqi5iVVVVF7GqqqqLWFVV1UWsqqrqIlZVVXURq6qquohVVVVdxKqqqi5iVVVV'
    'F3GCqqqqLmJVVVUXsaqqqotYVVXVRayqquoiVlVVdRGrqqq6iFVVVV3EqqqqLmJVVVUXsaqq'
    'qotYVVXVRawq7dcxDQAAAICg/q1tYAI2EvgJAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAi'
    'AgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhE'
    'AAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAGARAQAAsIgAAABYRAAAACwi'
    'AAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUE'
    'AADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgA'
    'AABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEA'
    'AAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgA'
    'AIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEA'
    'ALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAA'
    'ABYRAAAAiwgAAIBFBAAAwCICAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAA'
    'AIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAA'
    'YBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAA'
    'LCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAAsIgAAABYRAAAACwiAAAA'
    'FhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADA'
    'IgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABY'
    'RAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACL'
    'qAIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACA'
    'RQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACw'
    'iAAAAFhEAAAALCIAAAAWEQAAAIsIAACARQQAAMAiAgAAYBEBAACwiAAAAFhEAAAALCIAAAAW'
    'EQAAAIsIAACARQQAAMAiAgAAYBFVAAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAA'
    'iwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABg'
    'EQEAALCIAAAAWEQAAAAsIgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAs'
    'IgAAABYRAAAAiwgAAIBFBAAAwCICAABgEQEAALCIAAAAWEQAAAAsogQAAABYRAAAACwiAAAA'
    'FhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADA'
    'IgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABY'
    'RAAAACwiAAAAFhEAAACLCAAAgEUEAADAIgIAAGARAQAAsIgAAABYRAAAACwiAAAAFhEAAACL'
    'CAAAABYRAAAAiwgAAIBFBAAAwCICAABwAhpOwrrWTdMcAAAAAElFTkSuQmCC'),
}.items()})

MANIFEST = json.dumps({
    'name': 'Sessions',
    'short_name': 'Sessions',
    'description': 'Resume, stop and start the Claude sessions in the workspace.',
    'start_url': '/',
    'scope': '/',
    'display': 'standalone',
    'orientation': 'portrait',
    'background_color': '#190D07',
    'theme_color': '#190D07',
    'icons': [
        {'src': '/icon-192.png', 'sizes': '192x192', 'type': 'image/png', 'purpose': 'any'},
        {'src': '/icon-512.png', 'sizes': '512x512', 'type': 'image/png', 'purpose': 'any'},
        {'src': '/icon-maskable-512.png', 'sizes': '512x512', 'type': 'image/png',
         'purpose': 'maskable'},
    ],
})

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<!-- The page's own background, before anything else arrives, so iOS never shows a blank light frame while it opens. -->
<style>html{background:#190D07}@media (prefers-color-scheme: light){html{background:#F3E1D7}}</style>
<!-- The list and the plan usage are asked for first, while the opening script, the stylesheets and the rest of the
     page are still on their way. The start-up code at the end takes these answers (same options as its own calls, so
     a signed-out 401 still sends the page to the sign-in). -->
<script>try { window.__boot = { sessions: fetch('/api/sessions', {cache: 'no-store'}), limits: fetch('/api/limits', {cache: 'no-store'}) };
  window.__boot.sessions.catch(function () {}); window.__boot.limits.catch(function () {}); } catch (e) {}</script>
<!-- Opening from the home screen: the parts settle into place like iOS after unlocking; light mode fades up from dark. -->
<!-- The shared scripts come from the site's main domain: this page's address without its first part
     (app.example.org loads them from example.org). The page works without them. -->
<script>window.osmosisRoot = 'https://' + location.hostname.replace(/^[^.]+\./, '');
document.write('<script src="' + osmosisRoot + '/osmosis-start.js?2"><\/script>');</script>
<script>
/* In its first frame as a home-screen app, iOS reports no status bar (a top safe area of 0) and then
   moves the whole page down by it. The page keeps the height this phone reported last time and uses
   it from the first frame, so nothing jumps (the header's top padding takes the larger of the two). */
(function () {
  /* Looks for three seconds, counted in time: on some iPhones iOS reports no status bar for longer than
     half a second, so nothing was remembered and the top sat under iOS's frosted top blur. */
  var root = document.documentElement, last = 0, until = performance.now() + 3000;
  try { last = +localStorage.getItem('safe-top') || 0; } catch (e) {}
  /* Nothing remembered yet (a first start, or a fresh install): use this screen size's usual status-bar height, so the
     top starts below the blur; the real height replaces it once iOS reports one. */
  var guess = { 874: 62, 956: 62, 852: 59, 932: 59, 912: 59, 844: 47, 926: 47, 896: 48, 812: 44 }[Math.max(screen.height, screen.width)] || 20;
  root.style.setProperty('--safe-top-last', (last || guess) + 'px');
  var probe = document.createElement('div');
  probe.style.cssText = 'position:fixed;top:0;left:0;width:0;height:env(safe-area-inset-top);visibility:hidden;pointer-events:none';
  root.appendChild(probe);
  var app = matchMedia('(display-mode: standalone) and (orientation: portrait)');
  /* iOS may not report the page as a home-screen app in its first frame either, so the page also
     marks itself from navigator.standalone, which is set from the start, and the header uses that. */
  var upright = matchMedia('(orientation: portrait)');
  /* As the home-screen app the page always fills the whole screen, but iOS sometimes lays it out
     shorter than that (812 of 874, and once 786): the list and the light
     then stopped above a flat dark strip. The screen's own height is always right, so the page takes
     its height from that (--app-h), only while it spans the whole screen width (not a smaller iPad window). */
  function mark() {
    var on = navigator.standalone === true && upright.matches;
    root.classList.toggle('ios-app', on);
    /* The iPhone's (and iPad's) home-screen app, either way up. Android's installed app also matches
       display-mode: standalone but has a plain rectangular screen with its bars outside or reported as
       safe areas, so the iPhone's corner and screen-height rules below hang off this class, not the media query. */
    root.classList.toggle('ios-home', navigator.standalone === true);
    if (on && Math.abs(innerWidth - Math.min(screen.width, screen.height)) < 2) {
      root.style.setProperty('--app-h', Math.max(screen.width, screen.height) + 'px');
    } else { root.style.removeProperty('--app-h'); }
  }
  mark();
  if (upright.addEventListener) { upright.addEventListener('change', mark); }
  addEventListener('resize', mark);
  function look() {
    var top = Math.round(probe.getBoundingClientRect().height);
    if (top > 0 && (app.matches || (navigator.standalone === true && upright.matches))) {
      if (top !== last) { try { localStorage.setItem('safe-top', top); } catch (e) {} }
      probe.remove();
    } else if (performance.now() < until) { requestAnimationFrame(look); } else { probe.remove(); }
  }
  look();
})();
</script>
<meta name="theme-color" content="#F3E1D7" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#190D07" media="(prefers-color-scheme: dark)">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<link rel="manifest" href="/manifest.json">
<link rel="stylesheet" href="/brand.css">
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<link rel="icon" type="image/png" sizes="32x32" href="/favicon.png">
<meta name="apple-mobile-web-app-capable" content="yes">
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">
<!-- What iOS shows while it starts the home-screen app, instead of black: this page's first frame in dark (iOS cannot pick a launch picture by theme). -->
<link rel="apple-touch-startup-image" media="screen and (device-width: 402px) and (device-height: 874px) and (-webkit-device-pixel-ratio: 3) and (orientation: portrait)" href="/startup-dark.png?v=2">
<!-- The font comes from here, not Google, fetched with the page. "optional" with the preload: the first frame waits the moment it takes, and the text never swaps font (and shifts) once drawn. -->
<link rel="preload" href="/fonts/manrope-v23-latin.woff2" as="font" type="font/woff2" crossorigin>
<style>@font-face { font-family: 'Manrope'; src: url('/fonts/manrope-v23-latin.woff2') format('woff2'); font-weight: 200 800; font-display: optional; }</style>
<title>Sessions</title>
<script src="/usage.js" defer></script>
<style>
/* ── Atmosphere ───────────────────────────────────────────────────────────
   A dark warm page with a faint field of coloured light behind it, and three
   levels standing on it, each a visible step from the last: the page, the cards
   (the usage, the search field, a card per session), and what is raised over
   the cards (the corner tiles, dialogs, messages). A card is a solid surface,
   not see-through glass: glass 3% lighter than the page ran into it.

   Shapes are soft and nothing has an outline: a surface stands off what is
   under it by its fill alone. A capsule is something you press (or type a search
   in). A state is a coloured word with its dot, a plain fact (a time, a model, a
   count) a muted icon and its value, both with nothing around them. Cards are
   rounded 24, a field sunk into one 16, a dialog 32.

   Colour means state, and each hue has exactly one job:

     orange  you pressed something and it is happening — the primary button,
             the focus ring, the starting card, the letters a search matched.
             Never a state a session reached on its own.
     green   running, and ready for you.
     amber   busy, on hold, and the context window filling up.
     ember   something failed — and the button that stops a running session,
             which is the one action that takes something away.
     grey    not running: a plain card, no tint, no lit dot. */
/* What moves or fades does it by one of these numbers, never by transform or opacity itself. For as long as one of those
   runs, the browser lifts the part out of the page, with whatever lies over it, and puts it all back at the end; on a tablet
   each new drawing is missing for a frame or more, and whole cards blinked. A registered number only paints. What floats over
   the page (the corner tiles, the pinned cards, a dialog) keeps a drawing of its own for good instead, but not on an iPhone,
   which never blinked and draws live text on such a one badly. test_nothing_flashes.py checks. */
@property --dip{syntax:'<number>';inherits:false;initial-value:1}
@property --show{syntax:'<number>';inherits:false;initial-value:1}
@property --turn{syntax:'<angle>';inherits:false;initial-value:0deg}
@property --slide-x{syntax:'<length>';inherits:false;initial-value:0px}
@property --slide-y{syntax:'<length>';inherits:false;initial-value:0px}
@property --lit{syntax:'<number>';inherits:true;initial-value:0}
@supports not (-webkit-touch-callout:none){
  #app,#stopall,#signin,#pushask,dialog{will-change:transform,opacity}
  #page,#floats{will-change:transform}
  dialog::backdrop{will-change:opacity}}
:root{
  --night:#190D07; --text:#F7EDE7; --soft:#BB9D8D;
  --rose:var(--brand);    /* this service's colour, from /brand.css (its icon's burnt orange) — interaction */
  --violet:#7C5CFF;  /* the cold end of the light field, and a shell */
  --orchid:#C9593D;  /* the field's third hue, so its neighbours differ */
  --live:#55C157;    /* a running session */
  --amber:#FFA426;   /* busy, and the context window filling */
  --ember:#FF5A3C;   /* a failure, and what stops a session */
  --on-rose:#190D07; /* text on those fills: ink here, white by day */
  /* The surfaces, deepest to highest; the page itself is --night. Each is at
     least 1.2:1 against the one under it, since nothing else marks its edge. */
  --card:rgb(56,37,27);
  --card-hi:rgb(65,44,33);      /* a card under the pointer or a finger */
  --float:rgb(78,51,36);
  --well:rgba(0,0,0,.28);       /* sunk into a card or a dialog: a field, a track */
  --lift:255,255,255;           /* faint fills: light by night, ink by day */
  --notice:16%;                 /* how much of its colour tints a notice */
  --card-shadow:none;           /* by day only: on a dark page a shadow says nothing */
  /* Raised: a lit top edge and a shadow in three layers from one light above. */
  --float-shadow:inset 0 1px 0 rgba(255,255,255,.14),0 1px 2px rgba(0,0,0,.5),
    0 8px 18px rgba(0,0,0,.45),0 24px 52px rgba(0,0,0,.65);
  --scrim:rgba(14,6,3,.72);
  --lit:0;           /* how strongly a card is tinted by its state */
  --field-opacity:.42;
  /* Type: five sizes. 12 units and tile labels, 13 facts, 15 names in a short
     row, headings and buttons, 17 a running session's name, 28 the page's.
     Weights: 500, 600, and 800 for the page's name alone. */
  --f-unit:12px; --f-fact:13px; --f-text:15px; --f-name:17px; --f-page:28px;
  --r-well:16px; --r-card:24px; --r-raised:32px; --r-pill:999px;
  /* Motion: one scale, one curve in, one curve out, no overshoot. */
  --press:.11s; --quick:.18s; --move:.28s;
  --ease:cubic-bezier(.2,.8,.2,1); --leave:cubic-bezier(.4,0,1,1);
  color-scheme:light dark;
}
/* When the phone is set to light, the same room by day: a peach floor deep
   enough for near-white cards to stand on, ink for text and lines, and the
   state colours a shade deeper so they read on white. */
@media (prefers-color-scheme:light){
  :root{
    --night:#F3E1D7; --text:#28160B; --soft:#6B5143;
    --rose:var(--brand-ink); --live:#2F9E3C; --ember:#E0402A; --on-rose:#fff;
    --card:rgb(255,252,250);
    --card-hi:rgb(255,255,255);
    --float:rgb(255,255,255);
    --well:rgba(104,50,14,.12);
    --lift:68,28,2;
    --notice:9%;
    --card-shadow:0 1px 2px rgba(79,33,0,.05),0 8px 24px rgba(79,33,0,.07);
    --float-shadow:inset 0 1px 0 #fff,0 1px 2px rgba(79,33,0,.18),
      0 8px 18px rgba(79,33,0,.16),0 24px 52px rgba(79,33,0,.28);
    --scrim:rgba(58,27,9,.36);
    --field-opacity:.3;
  }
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
  font-weight:500;font-size:var(--f-text);line-height:1.5;
  -webkit-font-smoothing:antialiased;
  position:relative;overflow-x:hidden;
  /* Touch: dvh, so hiding the iOS address bar doesn't leave the layout short
     by exactly the height of the address bar. env() keeps content clear of the
     notch and the home indicator under viewport-fit=cover. */
  /* The window itself never scrolls: the name stays put and only the list
     under it moves. */
  height:calc(100vh / var(--z, 1));
  height:calc(100dvh / var(--z, 1));
  overflow:hidden;
  display:flex;flex-direction:column;
  padding:0 calc(clamp(14px,3.4vw,40px) + env(safe-area-inset-right))
          0 calc(clamp(14px,3.4vw,40px) + env(safe-area-inset-left));
  -webkit-tap-highlight-color:transparent;
}

/* ── the light field ─────────────────────────────────────────────────────
   Seven sources in this page's family, faint: colour for the room, never enough
   to eat the step between the page and a card. */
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
  opacity:var(--field-opacity);
  will-change:transform;
  animation:drift 48s ease-in-out infinite alternate;
}
@keyframes drift{
  from{transform:translate3d(-2%,-1%,0) scale(1.02)}
  to  {transform:translate3d(3%,2%,0) scale(1.1)}
}
/* Nothing should animate in a tab you are not looking at. */
.field.rest{animation-play-state:paused}

.wrap{position:relative;z-index:1;flex:1;min-height:0;
  max-width:1180px;width:100%;margin:0 auto;
  display:flex;flex-direction:column}

/* A home-screen app on iOS lays the page out short of the screen (812 of 874,
   once 786) and cuts off anything fixed or sized to the window there, which left
   a dark band at the bottom. So the body, the light, the page and the messages
   take the screen's own height (--app-h, set in the head; 100vh where it is not
   set, as Care does), and the badge is lowered by the same difference. They hang
   off html.ios-home, which the head sets from the first frame from
   navigator.standalone (iOS does not always report the page as a home-screen app
   in its first frame). Android's installed app has a plain rectangular window,
   taller than 100vh can say, so it keeps the browser tab's layout: the corner
   tiles stood 14px from an edge hidden under the gesture bar, over the badge. */
html.ios-home,html.ios-home body{overflow:hidden}
html.ios-home body{height:calc(var(--app-h, 100vh) / var(--z, 1))}
html.ios-home .field,html.ios-home #floats,html.ios-home #app,html.ios-home #stopall{position:absolute}
html.ios-home .wrap{position:absolute;top:0;height:calc(var(--app-h, 100vh) / var(--z, 1));width:auto;
  left:calc(clamp(14px,3.4vw,40px) + env(safe-area-inset-left));
  right:calc(clamp(14px,3.4vw,40px) + env(safe-area-inset-right))}
html.ios-home #osmosis-ver{position:absolute;bottom:calc(24px + 100% - var(--app-h, 100vh) / var(--z, 1))}
/* Measured from the screen's real edge, not above the home bar, so the
   tile's outer curve runs alongside the screen's corner. */
html.ios-home #app,html.ios-home #stopall{bottom:14px}
html.ios-app,html.ios-app body{overflow:hidden}
html.ios-app body{height:calc(var(--app-h, 100vh) / var(--z, 1))}
html.ios-app .field,html.ios-app #floats,html.ios-app #app,html.ios-app #stopall{position:absolute}
html.ios-app .wrap{position:absolute;top:0;height:calc(var(--app-h, 100vh) / var(--z, 1));width:auto;
  left:calc(clamp(14px,3.4vw,40px) + env(safe-area-inset-left));
  right:calc(clamp(14px,3.4vw,40px) + env(safe-area-inset-right))}
html.ios-app #osmosis-ver{position:absolute;bottom:calc(24px + 100% - var(--app-h, 100vh) / var(--z, 1))}
html.ios-app #app,html.ios-app #stopall{bottom:14px}
/* Upright there is nothing to keep clear of at the sides, but just after the phone is
   turned back iOS still reports the 62px it kept clear while sideways. The column was
   then laid out 250 wide, and the cards stayed that narrow once the 62px were gone (the
   list's own box is the screen's width both times, so iOS did not lay them out again). */
@media (orientation:portrait){html.ios-home .wrap{left:clamp(14px,3.4vw,40px);right:clamp(14px,3.4vw,40px)}
html.ios-app .wrap{left:clamp(14px,3.4vw,40px);right:clamp(14px,3.4vw,40px)}}

/* The list under the name is the only thing that scrolls. Full window width,
   so the scroll bar runs along the screen's edge rather than the column's, and
   cards fade out under the name instead of being cut off at a hard line. */
#page{flex:1;min-height:0;overflow-y:auto;overscroll-behavior:contain;scrollbar-width:none;
  margin:0 calc(50% - 50vw / var(--z, 1));
  padding:clamp(16px,2.6vw,26px) calc(50vw / var(--z, 1) - 50%)
          max(calc(32px + 76px + 16px + env(safe-area-inset-bottom)), /* clears the Claude button */
              calc(var(--pinned-room,0px) + 16px));
  /* --pinned-room is how far up the screen the pinned cards (sign-in, launch
     failures) reach, measured by the page, so the last session can always be
     scrolled clear of them. */
  /* Faded at the top under the name only. The list runs to the bottom of the
     screen under the corner tiles, at full strength: a fade along the bottom
     looked like a washed-out smear. */
  -webkit-mask-image:linear-gradient(to bottom,transparent,#000 14px);
  mask-image:linear-gradient(to bottom,transparent,#000 14px)}
#page::-webkit-scrollbar{display:none}

/* ── header ───────────────────────────────────────────────────────────── */
/* Above the list rather than over it. */
header{flex:none;display:flex;align-items:flex-start;justify-content:space-between;
  gap:14px;
  padding:calc(clamp(20px,4vw,44px) + env(safe-area-inset-top)) 0 6px}
/* As an iPhone home-screen app, iOS 27 lays its own frosted blur over the top
   ~98pt of the screen, whatever the page draws there, and it blurred the name.
   Nothing on the page turns it off, so there the header starts 1.75rem lower and
   the blur only covers plain background (as Transport does). Portrait only. */
html.ios-app header{padding-top:calc(clamp(20px,4vw,44px) + max(env(safe-area-inset-top), var(--safe-top-last, 0px)) + 1.75rem)}
/* The title also shows and hides the sign-in card; a press dips it slightly. */
#mark{cursor:pointer;user-select:none;-webkit-user-select:none;
  -webkit-tap-highlight-color:transparent;opacity:var(--show);transition:--show var(--press) var(--ease)}
#mark:active{--show:.6}
.mark{font-size:var(--f-page);font-weight:800;letter-spacing:-.03em;
  margin:0}
.head{min-width:0}

/* + New: the page's one filled button. */
button{font-family:inherit;scale:var(--dip)}
.outline{flex:none;
  display:inline-flex;align-items:center;height:44px;padding:0 18px;
  border-radius:var(--r-pill);cursor:pointer;touch-action:manipulation;
  font-size:var(--f-text);font-weight:600;letter-spacing:-.01em;border:0;
  transition:background var(--quick) var(--ease),--dip var(--press) var(--ease)}

.tools{flex:none;display:flex;gap:8px}
/* The brand colour itself, not darkened: mixed toward the deep brown the dark
   ink on it read at 4.2:1, under the 4.5 text needs; on the brand it is 5.0. */
.outline.add{color:var(--on-rose);background:var(--rose)}
@media (hover:hover) and (pointer:fine){
.outline.add:hover{background:color-mix(in srgb,var(--rose) 88%,var(--text))}}
/* Opens the Claude app (its Code tab on the phone), where these sessions are
   driven from. claude:// is the app's own link scheme on iOS, Android, macOS
   and Windows. Claude's own logo (the same drawing as Health's Claude tab),
   lit in this page's orange the way Health lights it in its green. It floats in
   the bottom-right corner, under the thumb, across from the version badge, so
   nothing appearing in the header can push it around.
   It is a tile tucked into that corner, and its outer corner follows the
   screen's own curve: a phone's corners have a radius of 62pt, and
   a curve sitting 14pt inside one runs alongside it when its radius is the
   other 48. The three inner corners are a card's. No outline: its lit top edge
   and its shadow lift it off the cards it floats over. */
/* In a browser tab the version badge is a chip in the bottom-left corner, 25px
   tall from the edge, and Stop all sat 11px over it: the tiles stand 32px up
   there. On the home screen (the rules near the top) the badge is a band
   around the screen's corner instead and the tiles go back to 14px. */
#app,#stopall{position:fixed;z-index:31;
  bottom:calc(32px + env(safe-area-inset-bottom));
  width:76px;height:76px;padding:0;margin:0;
  display:flex;flex-direction:column;gap:4px;align-items:center;justify-content:center;
  font:inherit;cursor:pointer;
  text-decoration:none;-webkit-tap-highlight-color:transparent;
  touch-action:manipulation;
  background:var(--float);border:0;
  box-shadow:var(--float-shadow);
  scale:var(--dip);
  transition:background var(--quick) var(--ease),--dip var(--press) var(--ease),
    transform var(--move) var(--ease),opacity var(--quick) var(--ease),visibility 0s}
#app{right:calc(14px + env(safe-area-inset-right));
  border-radius:24px 24px 48px 24px;color:color-mix(in srgb,var(--rose) 84%,var(--text))}
/* Stop all: the Claude tile's twin in the bottom-left corner, in each card's
   Stop colours. It shows while two or more sessions run and
   nothing is being searched. The version badge's band runs around its outer
   curve (both follow the screen's corner), so it sits above the badge's wide
   tap area and the badge keeps the rim outside it. */
#stopall{left:calc(14px + env(safe-area-inset-left));z-index:2147483001;
  border-radius:24px 24px 24px 48px;
  color:color-mix(in srgb,var(--ember) 72%,var(--text));
  font-size:var(--f-unit);font-weight:600;letter-spacing:-.01em;line-height:1}
#stopall svg{width:22px;height:22px}
/* The tiles step down out of the way while the list scrolls down and come back
   on the way up and near either end (the rule for floating buttons, as
   Home Control does it); Stop all also steps away while it has nothing to do.
   Out of the tap order too once gone. */
#app.away,#stopall.away,#stopall.off{transform:translateY(calc(100% + 20px + env(safe-area-inset-bottom)));
  opacity:0;pointer-events:none;visibility:hidden;
  transition:transform var(--quick) var(--leave),opacity var(--quick) var(--leave),visibility 0s linear var(--quick)}
/* The logo fills just over half the tile, the share an app mark takes in its
   icon, and its frame is the drawing's own 24 units so no ray tip is cut off. */
#app svg{width:40px;height:40px}
#app:active,#stopall:active{--dip:.97}
@media (hover:hover) and (pointer:fine){
#app:hover,#stopall:hover{background:color-mix(in srgb,var(--float) 90%,var(--text))}}
@media (prefers-reduced-motion:reduce){#app,#app.away,#stopall,#stopall.away,#stopall.off{transition:none}}

main{padding-bottom:72px}

/* ── plan usage ───────────────────────────────────────────────────────────
   Health's limit rings (5-hour, weekly, each model's weekly limit), open on
   every opening of the page. A tap anywhere on it folds it to
   one 44pt line of small rings, and a tap there opens it again. Open, the
   rings fill the card: no empty heading line above them, and on a wide screen
   each ring sits beside its words (Health's <usage-rings fit>), so the card is
   one ring tall instead of mostly empty. It sits between the header and the list, outside the
   part that scrolls. */
.quota{flex:none;margin:12px 0 0;border-radius:var(--r-card);
  background:var(--card);box-shadow:var(--card-shadow);color:var(--soft);
  scale:var(--dip);transition:background var(--quick) var(--ease),--dip var(--press) var(--ease)}
.quota:active{--dip:.985}
.quota .qh:active{--dip:1}   /* folded, the card under it is what presses */
.quota[hidden]{display:none}
.ghost .quota{display:flex;align-items:center;justify-content:center;gap:10px;min-height:182px;padding:0 14px}
@media (min-width:620px){.ghost .quota{min-height:108px}}
@media (hover:hover) and (pointer:fine){
  .quota:hover{background:var(--card-hi);--ring-gap:var(--card-hi)}
}
.quota .qhw{display:grid;grid-template-rows:1fr;transition:grid-template-rows var(--move) var(--ease)}
.quota.open .qhw{grid-template-rows:0fr}
.quota .qhw>div{min-height:0;overflow:hidden}
/* Open, the heading has no height, so a keyboard focus on it rings the card. */
.quota:has(.qh:focus-visible){outline:2px solid var(--live);outline-offset:2px}
.quota .qh:focus-visible{outline:none}
.quota.open .qi{cursor:pointer;-webkit-tap-highlight-color:transparent}
.quota .qh{position:relative;width:100%;min-height:44px;margin:0;padding:0 14px;border:0;border-radius:inherit;background:none;
  display:flex;align-items:center;justify-content:center;gap:8px;cursor:pointer;touch-action:manipulation;
  font:inherit;color:var(--soft);-webkit-tap-highlight-color:transparent}
/* No heading word and no arrow: the small rings sit in the
   middle of the card, and the whole card is what opens and folds it. */
/* Folded, each limit is a small copy of its ring: the arc in the ring's colour
   and what is left, in the rings' order, so the glance needs no opening. They
   fade while open, where the big rings say it. */
.quota .qc{display:flex;align-items:center;gap:16px;min-width:0;opacity:var(--show);transition:--show var(--quick) var(--ease)}
.quota.open .qc{--show:0}
.quota .qc span{display:inline-flex;align-items:center;gap:6px;font-size:var(--f-fact);font-weight:600;
  white-space:nowrap;color:var(--text);font-variant-numeric:tabular-nums}
.quota .qc svg{width:18px;height:18px;flex:none;transform:rotate(-90deg);overflow:visible}
.quota .qc circle{fill:none;stroke-width:3}
.quota .qc .t{stroke:rgba(var(--lift),.14)}
.quota .qc .f{stroke:var(--live);stroke-linecap:round}
.quota .qc .warn .f{stroke:var(--amber)}
.quota .qc .bad .f{stroke:var(--ember)}
.quota .qc .warn{color:color-mix(in srgb,var(--amber) 72%,var(--text))}
.quota .qc .bad{color:color-mix(in srgb,var(--ember) 70%,var(--text))}
.quota .qc .none{color:var(--soft)}
/* Opening grows the card smoothly to the rings' height; folded, the rings are
   out of the tab order too. */
.quota .qb{display:grid;grid-template-rows:0fr;transition:grid-template-rows var(--move) var(--ease)}
.quota.open .qb{grid-template-rows:1fr}
.quota .qi{min-height:0;overflow:hidden;visibility:hidden;transition:visibility 0s var(--move)}
.quota.open .qi{visibility:visible;transition:none}
/* The row itself (which limits, their rings, the grid) is Health's shared one; only its spacing is here. */
.quota .rings{padding:15px 9px}
@media (prefers-reduced-motion:reduce){
  .quota .qb,.quota .qc,.quota .qhw{transition:none}
}
/* The ring itself is Health's shared one (usage.js); this gives it the page's
   colours. The gap behind the even-use tick is the card's colour. */
.quota usage-ring{--ur-ok:var(--live);--ur-warn:var(--amber);--ur-bad:var(--ember);
  --ur-track:rgba(var(--lift),.13);--ur-tick:var(--text);--ur-gap:var(--ring-gap,var(--card));
  --ur-ink:var(--text);--ur-soft:var(--soft);--ur-faint:var(--soft);
  --ur-ok-ink:color-mix(in srgb,var(--live) 72%,var(--text));--ur-ok-bg:color-mix(in srgb,var(--live) 15%,transparent);
  --ur-warn-ink:color-mix(in srgb,var(--amber) 72%,var(--text));--ur-warn-bg:color-mix(in srgb,var(--amber) 15%,transparent);
  --ur-bad-ink:color-mix(in srgb,var(--ember) 70%,var(--text));--ur-bad-bg:color-mix(in srgb,var(--ember) 14%,transparent)}

/* ── search ───────────────────────────────────────────────────────────── */
/* Pinned with the usage strip above the list, so it is always in reach. */
#find{flex:none;position:relative;display:flex;align-items:center;gap:10px;
  margin:12px 0 0;padding:0 0 0 16px;height:44px;
  background:var(--card);border-radius:var(--r-pill);box-shadow:var(--card-shadow);
  transition:box-shadow var(--quick) var(--ease)}
#find:focus-within{box-shadow:0 0 0 2px var(--rose)}
#find>svg{width:16px;height:16px;flex:none;color:var(--soft);
  transition:color var(--quick) var(--ease)}
#find:focus-within>svg{color:color-mix(in srgb,var(--rose) 80%,var(--text))}
/* 16px, not smaller: iOS Safari force-zooms the page when a focused input is
   under 16px, and the viewport sets no maximum-scale to bound it, so it stays
   zoomed until the user pinches back out. */
#q{flex:1;min-width:0;align-self:stretch;border:0;outline:0;background:none;color:var(--text);
  font-family:inherit;font-size:var(--f-name);font-weight:500;padding:0}
#q::placeholder{color:var(--soft)}
/* Safari and Chrome draw their own clear button in a search field, in their
   own place and their own grey. This page has one of its own. */
#q::-webkit-search-cancel-button{-webkit-appearance:none;appearance:none}
#count{flex:none;color:var(--soft);font-size:var(--f-fact);font-weight:500;
  font-variant-numeric:tabular-nums}
#count:empty{display:none}
/* Only there when there is something to clear — an × over an empty field is a
   control that does nothing. */
#clear{flex:none;width:44px;height:44px;display:grid;place-items:center;
  border:0;border-radius:50%;background:none;cursor:pointer;
  color:var(--soft);font-family:inherit;font-size:var(--f-name);line-height:1;
  transition:color var(--quick) var(--ease)}
@media (hover:hover) and (pointer:fine){
#clear:hover{color:var(--text)}}
#clear[hidden]{display:none}

/* ── the cards ────────────────────────────────────────────────────────────
   One card layout at every width — two-up on the phone, filling out into more
   columns as the screen allows. The card is a grid of named areas over the
   same DOM the list used, so there is still only one markup path. The rows are
   auto/auto/auto/1fr/auto: cards stretch to the tallest in their grid row and
   the slack collects above the button, so every button in a row lines up. */
#list{position:relative;display:grid;gap:10px;grid-template-columns:minmax(0,1fr)}

/* Stopped sessions: one line each under their own heading, so the running
   ones are what the screen opens on and the history still fits a thumb's
   scroll. Name and when on the left, how full its context is, then Resume. */
#list>.group-head{grid-column:1/-1;margin:26px 0 -1px;min-height:22px;
  display:flex;align-items:center;justify-content:space-between;gap:12px}
#list>.group-head:first-child{margin-top:0}
#list>.group-head h2{margin:0;color:var(--text);
  font-size:var(--f-text);line-height:22px;font-weight:600;letter-spacing:-.01em}
#list>.group-head .n{margin-left:6px;color:var(--soft);font-weight:500;font-variant-numeric:tabular-nums}
/* Older: the heading is the button that opens and closes the fold. */
#list>.group-head.fold h2{flex:1}
#list>.group-head.fold button{width:100%;min-height:44px;margin:-12px 0;padding:0;border:0;background:none;
  display:flex;align-items:center;gap:6px;cursor:pointer;touch-action:manipulation;
  font:inherit;letter-spacing:inherit;color:inherit;text-align:left;
  -webkit-tap-highlight-color:transparent}
#list>.group-head.fold button:disabled{cursor:default}
#list>.group-head.fold button:active:not(:disabled){opacity:.6;--dip:1;transition:none}
#list>.group-head.fold .n{margin-left:0}
#list>.group-head.fold svg{width:12px;height:12px;margin-left:auto;color:var(--soft);rotate:var(--turn);transition:--turn var(--quick) var(--ease)}
#list>.group-head.fold.open svg{--turn:180deg}
#list>.group-head.fold button:disabled svg{display:none}
@media (prefers-reduced-motion:reduce){#list>.group-head.fold svg{transition:none}}
.row.compact{grid-column:1/-1;padding-top:10px;padding-bottom:10px;
  grid-template-columns:auto minmax(0,1fr) auto auto;
  grid-template-rows:auto auto;
  grid-template-areas:
    "dot title num   btn"
    "dot facts gauge btn";
  align-items:center}
.row.compact>.dot{align-self:center;margin:0 10px 0 0}
.row.compact .title{-webkit-line-clamp:1;font-size:var(--f-text);line-height:21px}
.row.compact .facts{margin-top:2px;flex-wrap:nowrap;overflow:hidden}
/* A short row has no line for the model chip: its grid has no model area, so the
   chip fell into a third row of its own under the button. */
.row.compact .badges{display:none}
.row.compact .ctxbig{justify-self:end;margin:0 12px 0 12px;
  font-size:var(--f-fact);letter-spacing:-.01em}
.row.compact .ctxbig .unit{display:none}
.row.compact .gauge{width:40px;justify-self:end;margin:6px 12px 0 12px;height:3px}
/* The narrowest phones, or one set to larger text: the time gives up its clock
   and the figure some of its margin, so the words fit instead of being cut. */
@media (max-width:339.98px){
  .row.compact .when svg{display:none}
  .row.compact .ctxbig,.row.compact .gauge{margin-left:6px;margin-right:6px}}
/* A live short row (a helper) shows its memory under the number, in the
   gauge's place: sharing the number's cell drew the dash through "MB". */
@media (min-width:560px){
  .row.compact .mem{grid-area:gauge;justify-self:end;align-self:start;
    margin:3px 12px 0 12px}
  .row.compact .meta:has(.mem) .gauge{display:none}}
/* Resume is the same size, and the same distance from the edge, as a running
   card's Stop: the two sat side by side 82 and 95px wide, 15 and 10px in.
   Only a longer word ("Compacting…") makes it wider. */
.row.compact>button{grid-row:1/3;margin:4px 0;width:auto;min-width:var(--btn-w)}
/* Repeated on every row, so a tint of the action's colour: the filled orange is
   + New's alone. */
.row.compact>button.go{color:color-mix(in srgb,var(--rose) 72%,var(--text));
  background:color-mix(in srgb,var(--rose) 14%,transparent)}
@media (hover:hover) and (pointer:fine){
.row.compact>button.go:hover:not(:disabled){
  background:color-mix(in srgb,var(--rose) 24%,transparent)}}

.row{
  position:relative;isolation:isolate;overflow:hidden;
  --btn-w:92px;                     /* every card's button, Stop or Resume */
  --c:var(--soft);                  /* its state's colour; stopped has none */
  padding:13px 16px;border-radius:var(--r-card);
  background:var(--card);box-shadow:var(--card-shadow);
  /* A running card is a full-width row: its name, then one line of what it is
     doing, then how full its context is as a bar with the figure at its end.
     Stop sits to the right of the name and facts, out of the bar's way. */
  /* The right column is one width on every card, so the Stops line up and
     every bar ends at the same place whatever its figure. */
  display:grid;grid-template-columns:auto minmax(0,1fr) calc(var(--btn-w) + 14px);
  grid-template-rows:auto auto auto;
  grid-template-areas:
    "dot title btn"
    ".   facts btn"
    ".   gauge num";
  transition:background var(--quick) var(--ease)}
/* The countdown on a card the held list is about to move: the card's own outline,
   lit in its state colour, starts and ends at the very tip of the top-left corner;
   it runs out back towards that tip and is gone the moment the card moves. */
.row>.soon{position:absolute;inset:0;z-index:1;pointer-events:none}
/* Run out by the time a card moves: never lit again while it slides or folds away. */
.row.leaving>.soon{display:none}
.row>.soon svg{position:absolute;inset:1px;width:calc(100% - 2px);height:calc(100% - 2px);overflow:visible}
.row>.soon path{fill:none;stroke-width:2;stroke-linecap:round;stroke-dasharray:1 1;
  stroke:color-mix(in srgb,var(--c) 85%,var(--text));
  filter:drop-shadow(0 0 3px color-mix(in srgb,var(--c) 80%,transparent))}
/* A live card is tinted by its state from its lower left corner, so what runs
   reads down the list without a word; a stopped one is plain. */
.row::before{content:'';position:absolute;z-index:-1;inset:-40%;
  background:radial-gradient(50% 50% at 30% 110%,var(--c) 0%,transparent 68%);
  opacity:var(--lit);transition:--lit var(--quick) var(--ease)}
.row.on{--c:var(--live);--lit:.26}
.row.starting{--c:var(--rose);--lit:.34}
/* A launch that died is a failure, which is the one thing ember is for. */
.row.bad{--c:var(--ember);--lit:.3}

.dot{grid-area:dot;width:8px;height:8px;border-radius:50%;
  background:color-mix(in srgb,var(--soft) 38%,transparent);
  align-self:start;margin:7px 10px 0 0}
.dot.on{background:var(--live)}
/* Busy matches its pill: orange and pulsing while a reply is being written;
   idle settles back to green. */
.dot.busy{background:var(--amber);
  animation:pulse 1.6s ease-in-out infinite}
.dot.starting{background:var(--rose);
  animation:pulse 1.6s ease-in-out infinite}
/* The dot and the word under it say one state, so the dot takes the word's colour. */
.row.bad>.dot,.row:has(.state.wait)>.dot,.row:has(.state.stopping)>.dot{background:var(--ember)}
.row:has(.state.hold)>.dot{background:var(--amber)}
.row:has(.state.shell)>.dot{background:var(--violet)}
.row:has(.state.limit)>.dot{background:var(--soft);animation:none}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
/* The search's offer to start a session: a plus in the dot's place. */
.dot.plus{position:relative;width:11px;height:11px;margin-left:-2px;margin-right:9px;background:none}
.dot.plus::before,.dot.plus::after{content:'';position:absolute;left:0;right:0;top:4.5px;height:2px;
  border-radius:1px;background:var(--rose)}
.dot.plus::after{transform:rotate(90deg)}
/* A place for a session that is not there yet: the one dashed line on the page. */
.row.startnew{padding:9px 15px;border:1px dashed color-mix(in srgb,var(--rose) 45%,transparent)}
@media (prefers-reduced-motion:reduce){.dot{animation:none!important}}

/* display:contents dissolves the wrapper so its children land in the card's
   grid directly. */
.meta{display:contents}
.title{grid-area:title;align-self:center;font-size:var(--f-name);font-weight:600;letter-spacing:-.02em;
  line-height:22px;
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;
  overflow:hidden}
.facts{grid-area:facts;align-self:start;color:var(--soft);
  font-size:var(--f-fact);font-weight:500;margin-top:6px;line-height:20px;
  font-variant-numeric:tabular-nums;overflow-wrap:anywhere;
  display:flex;align-items:center;gap:12px;white-space:nowrap;min-width:0;
  flex-wrap:nowrap}
/* An error takes the time's place on the same line, cut short rather than
   wrapped, so a failed card stays the size of every other card. */
.facts .err{min-width:0;overflow:hidden;text-overflow:ellipsis;
  color:color-mix(in srgb,var(--ember) 62%,var(--text))}

/* The state is a coloured word, the card's own dot standing for it at the start
   of the line above; a fill round it competed with the Stop capsule beside it. The
   time, the model and the compactions are plain facts, a muted icon and its value.
   All four share one height, type and icon gap, so they read as one set. */
.state,.when,.model,.squeeze{box-sizing:border-box;height:20px;
  display:inline-flex;align-items:center;gap:5px;
  color:var(--soft);font-size:var(--f-fact);font-weight:500;line-height:1;letter-spacing:-.01em;
  font-variant-numeric:tabular-nums;white-space:nowrap}
/* What a live session is doing: amber is working or on hold, green is ready for
   you, red is waiting on your answer, violet is a shell, orange is starting. */
.state{--s:var(--soft);flex:none;
  color:color-mix(in srgb,var(--s) 62%,var(--text));
  font-weight:600}
.state.busy{--s:var(--amber)}
.state.idle{--s:var(--live)}
.state.wait{--s:var(--ember)}
.state.shell{--s:var(--violet)}
.state.starting{--s:var(--rose)}
.state.stopping{--s:var(--ember)}
.state.limit{--s:var(--soft)}
/* On hold: idle between turns but mid-task, waiting on another session or a
   deploy. Amber like Busy, because it is not done and not to be closed. */
.state.hold{--s:var(--amber)}
/* The list drawn from the phone's own copy while the server has not answered yet: what a running
   session is doing right now is not known, so its dot and state show grey, not a colour that may be
   out of date. Only if the answer is late (150 ms); it is usually in before the opening is over. */
html.unsure .row.on .dot{background:color-mix(in srgb,var(--soft) 38%,transparent);animation:none}
html.unsure .row.on .state{--s:var(--soft)}
/* By day 72% of the state colour read 2.7:1 (Busy, On hold) and 4.3:1 (Idle), measured on the real
   pixels. The same hues, darker, pass. */
@media (prefers-color-scheme:light){
  .state{color:color-mix(in srgb,var(--s) 58%,var(--text))}
  .state.busy,.state.hold{color:color-mix(in srgb,var(--s) 45%,var(--text))}
  /* Stop's word over the redder glass of a helper row came to 4.5:1 or just under (the doubled class
     outranks the plain rule further down). */
  button.stop.stop{color:color-mix(in srgb,var(--ember) 56%,var(--text))}
}
/* When the session last wrote. */
.when{flex:none}
.when svg,.squeeze svg{width:12px;height:12px;flex:none;opacity:.85}
/* Which model a running session answers with, and how hard it thinks: a dial
   whose needle swings right with its effort (low to max), then the name. */
.badges{grid-area:model;margin-top:8px;min-width:0;
  display:flex;align-items:center;gap:12px}
.badges:empty{display:none}
.model{min-width:0}
.model svg{width:16px;height:11px;flex:none;overflow:visible;
  fill:none;stroke:currentColor;stroke-width:1.6;stroke-linecap:round}
.model svg .track{opacity:.25}
.model svg circle{fill:currentColor;stroke:none}
/* Past high the dial runs into the red: reddish at xhigh, full red at max. */
.model svg.hot{color:color-mix(in srgb,var(--ember) 60%,currentColor)}
.model svg.max{color:var(--ember)}
.model .nm{min-width:0;overflow:hidden;text-overflow:ellipsis}
/* How often it compacted by itself in the last hour, beside the model: both are
   about the session itself, and the line of facts has no room left on a phone.
   Only the count there; the word joins it where the card is wide enough. */
.squeeze{flex:none}
.squeeze .word{display:none}
@container (min-width:300px){.squeeze .word{display:inline}}

/* Memory: a phone card has room for neither it beside the hero nor a third
   item under the gauge, and a wrapped line would make that card taller than
   the rest, so it shows only from 560px, at the far end of the hero's line:
   both say how heavy the session is, and there it lines up down a column. */
.mem{display:none}
/* A running card's facts line is its own container, so the memory figure only
   shows where the line has room for it beside the state and the time: on a
   tablet's two columns (cards about 360px wide) it ran into Stop. */
.row:not(.compact) .facts{container-type:inline-size;flex-wrap:wrap;height:20px;overflow:hidden}
.row:not(.compact) .facts>*{flex:none}
@media (min-width:560px){
  .mem{display:block;color:var(--soft);font-variant-numeric:tabular-nums;
    font-size:var(--f-fact);font-weight:500}
}
/* On a running card the memory, the model and the compactions stand in the line
   of facts only where that line is wide enough to hold them (see below). */
.row:not(.compact) .facts>.mem,.facts>.model,.facts>.squeeze{display:none}

/* How full its context is: the figure at the end of its bar. */
.ctxbig{grid-area:num;justify-self:end;align-self:center;margin:8px 0 0 12px;
  font-size:var(--f-text);font-weight:600;letter-spacing:-.02em;line-height:1;white-space:nowrap;
  font-variant-numeric:tabular-nums}
/* Ember only past the wall, so it stays rare enough to mean something. Amber
   lives on the gauge alone — one signal per fact. */
.ctxbig.over{color:color-mix(in srgb,var(--ember) 80%,var(--text))}
.ctxbig.none{color:var(--soft);font-weight:500}
/* Compacted: a quiet mark with about what it carries now (or the word, when that
   was not recorded), never green (green is running). */
.ctxbig.compacted{display:inline-flex;align-items:center;gap:4px;
  color:var(--soft);font-size:var(--f-fact);font-weight:500;letter-spacing:0}
.ctxbig.compacted svg{width:10px;height:10px;flex:none;opacity:.8}
.ctxbig .unit{font-size:var(--f-unit);font-weight:500;color:var(--soft);letter-spacing:0;margin-left:4px}

/* A running card's bottom line: what it runs on (model and effort, how often it
   compacted) and how full its context is, so the line above stays one line of
   what it is doing and every card keeps the short height. */
.fuel{grid-area:gauge;align-self:center;margin-top:8px;min-width:0;min-height:20px;
  display:flex;align-items:center;gap:12px;container-type:inline-size}
.fuel>.model,.fuel>.squeeze{flex:none}
/* The model and the compactions each keep one width, the same on every card, so the
   bar after them starts at one place. The time stands right beside the state: held
   to the compactions' column it hung alone ("3hrs is so lonely far out there",
   user 2026-12-27). */
.row:not(.compact){--c1:86px;--c2:46px}
.fuel>.model{min-width:var(--c1)}
.fuel>.squeeze{min-width:var(--c2)}
.row:not(.compact) .facts>.when{margin-left:-4px}
/* Every bar starts and ends at the same place down the list, so how full each
   session is compares at a glance, with or without a compactions pill. */
.fuel>.gauge{flex:0 1 calc(100% - var(--c1) - var(--c2) - 24px);min-width:24px;margin:0 0 0 auto}
/* On the narrowest phones there is no room for the bar beside the two columns: it
   ran on under the figure. The figure says the same, so the bar goes. */
@container (max-width:179.98px){.fuel>.gauge{display:none}}
/* A wide card (three across on a desktop, two on a wide tablet) had the same two
   columns with the memory set beside them and the bar squeezed in after the
   compactions: five things at five places, "very scattered and hard to point out
   or read in a glance" (user 2026-12-26). There every fact stands in one run from
   the left, in one order (state, time, model, compactions, memory), and the bar
   below runs the card's whole width, so every bar starts and ends at the same
   place. A fact with no room left goes whole, the last first, never cut short:
   the line wraps and only its first row (20px) shows; that is set on the line
   itself above, since a container cannot be styled by its own width. The facts
   line and the bar's line are both containers of one width, so the two switch
   together. */
@container (min-width:250px){
  .row:not(.compact) .facts>.model,.row:not(.compact) .facts>.squeeze{display:inline-flex}
  .row:not(.compact) .facts>.mem{display:block;line-height:20px}
  .facts>.squeeze .word{display:none}
  .fuel>.model,.fuel>.squeeze{display:none}
  .fuel>.gauge{flex:1 1 auto;margin:0}
}
@container (min-width:400px){.facts>.squeeze .word{display:inline}}
.gauge{grid-area:gauge;align-self:center;margin-top:12px;height:4px;border-radius:999px;
  background:rgba(var(--lift),.14);overflow:hidden}
.gauge.none{visibility:hidden}
.gauge i{display:block;height:100%;border-radius:999px;
  background:var(--live);
  transition:width .45s var(--ease)}   /* the same 450 ms as the figure counting up beside it */
.gauge i.fill{background:var(--amber)}
.gauge i.over{background:var(--ember)}
.gauge i.about{opacity:.5}
@media (prefers-reduced-motion:reduce){.gauge i{transition:none}}


/* ── the card's action ──────────────────────────────────────────────────── */
.row>button{grid-area:btn;align-self:center;justify-self:stretch;margin:0 0 0 14px;padding:0 10px;height:36px;
  position:relative;z-index:1;
  border-radius:var(--r-pill);cursor:pointer;touch-action:manipulation;
  font-family:inherit;font-size:var(--f-text);font-weight:600;letter-spacing:-.01em;border:0;
  transition:background var(--quick) var(--ease),color var(--quick) var(--ease),--dip var(--press) var(--ease)}
/* 36 tall to the eye, a finger's 44 to the touch. */
.row>button::before{content:'';position:absolute;inset:-4px 0}
button.go{color:var(--on-rose);background:var(--rose)}
@media (hover:hover) and (pointer:fine){
button.go:hover:not(:disabled){background:color-mix(in srgb,var(--rose) 88%,var(--text))}}
/* Stop reads ember at rest — it is the button that takes a running thing away,
   and it should look like it before the pointer arrives. It is a tint
   rather than solid because stopping keeps the session's history and can be
   undone by resuming; the solid ember is saved for the press in the dialog
   that actually does it. */
button.stop{color:color-mix(in srgb,var(--ember) 66%,var(--text));
  background:color-mix(in srgb,var(--ember) 14%,transparent)}
@media (hover:hover) and (pointer:fine){
button.stop:hover:not(:disabled){
  background:color-mix(in srgb,var(--ember) 24%,transparent)}}
/* Touch: a finger has no hover, so the press carries the feedback. */
button:active:not(:disabled){--dip:.97;transition-duration:var(--press)}
/* Waiting is the resting state of a press that landed, not an error — so it
   goes quiet rather than looking broken. Last, so it wins over both fills. */
button:disabled{cursor:default;color:var(--soft);
  background:rgba(var(--lift),.07);
  --dip:1}
/* A full card's button while it waits holds a sign, not a word ("Stopping…"
   ran 13px out of the button). The two waits must not look alike:
   starting is Resume's own play triangle in the brand colour, the
   card's Starting colour, filling up from left to right as the session gets
   going (a turning ring said "loading", not "starting");
   stopping is the stop square in ember, fading in and out as it winds down. Shape, colour and motion all differ, so they tell apart even
   with motion off. After the plain disabled look, so these tints win. */
.row>button.boot:disabled{background:color-mix(in srgb,var(--rose) 14%,transparent)}
.row>button.stop:disabled{background:color-mix(in srgb,var(--ember) 14%,transparent)}
.row>button .rise{display:block;width:13px;height:15px;margin:auto;
  position:relative;left:1px;           /* a play sign's weight sits left of its box */
  --tri:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 13 15'%3E%3Cpath d='M1 2.2v10.6a1.2 1.2 0 0 0 1.8 1l9-5.3a1.2 1.2 0 0 0 0-2l-9-5.3A1.2 1.2 0 0 0 1 2.2z'/%3E%3C/svg%3E");
  -webkit-mask:var(--tri) center/contain no-repeat;mask:var(--tri) center/contain no-repeat;
  background:linear-gradient(90deg,var(--rose) 50%,color-mix(in srgb,var(--rose) 26%,transparent) 50%);
  background-size:200% 100%;background-position:0 0;
  animation:rise 1.6s cubic-bezier(.45,0,.3,1) infinite}
@keyframes rise{0%{background-position:100% 0}65%,100%{background-position:0 0}}
.row>button .halt{display:block;width:12px;height:12px;margin:auto;border-radius:3px;
  background:color-mix(in srgb,var(--ember) 80%,var(--text));
  animation:pulse 1.6s ease-in-out infinite}
@media (prefers-reduced-motion:reduce){.row>button .rise,.row>button .halt{animation:none}}
/* A running card opens that session in the Claude app when tapped anywhere
   but its Stop button. The link itself is invisible and only there for the
   keyboard; the card's press is the feedback. */
.row.on{cursor:pointer;-webkit-tap-highlight-color:transparent;
  scale:var(--dip);transition:background var(--quick) var(--ease),--dip var(--press) var(--ease)}
.row.on:active:not(:has(button:active)){--dip:.985;background:var(--card-hi)}
@media (hover:hover) and (pointer:fine){
.row.on:hover{background:var(--card-hi)}}
.row.on:has(a.open:focus-visible){outline:2px solid var(--rose);outline-offset:2px}
a.open,.row .open{position:absolute;inset:0;z-index:0;border-radius:inherit;
  -webkit-tap-highlight-color:transparent;-webkit-touch-callout:none;outline:none}
/* A starting card opens in the Claude app at a tap when its page there is known
   (a resume); a brand-new one takes the tap as "open it once it is up": the same
   press as a running card, and a small arrow in its Starting pill marks the one
   card that will open. */
.row.starting:has(.open){cursor:pointer;-webkit-tap-highlight-color:transparent;scale:var(--dip);transition:--dip var(--press) var(--ease)}
.row.starting:has(.open):active{--dip:.985}
.row.starting:has(.open:focus-visible){outline:2px solid var(--rose);outline-offset:2px}
/* On a phone only a finger on a link hands a session to the Claude app: a page
   that opens it by itself lands in iOS's in-app browser instead.
   So there the card that was waiting turns green and breathes,
   arrow still in its pill, until it is tapped. */
@keyframes row-go{0%,100%{box-shadow:0 0 14px 0 rgb(from var(--live) r g b / .3)}
  50%{box-shadow:0 0 26px 5px rgb(from var(--live) r g b / .6)}}
.row.go{--lit:.5;animation:row-go 1.6s ease-in-out infinite}
@media (prefers-reduced-motion:reduce){.row.go{animation:none;box-shadow:0 0 22px 4px rgb(from var(--live) r g b / .55)}}
.state .to{width:8px;height:8px;margin-left:-1px;vertical-align:0;fill:none;stroke:currentColor;
  stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}

/* The letters that answered what was typed. Orange, because this is the page
   responding to a keystroke — the same job the colour has everywhere else. */
.title mark{background:none;color:color-mix(in srgb,var(--rose) 72%,var(--text))}

#empty{color:var(--soft);text-align:center;font-size:var(--f-text)}
/* Alone on the page, it sits in the middle of the room the list would have had. */
#page:has(>#empty:not([hidden])){display:flex;flex-direction:column}
#empty:not([hidden]){flex:1;display:grid;place-items:center;min-height:88px}

/* ── dialogs ──────────────────────────────────────────────────────────────
   Native <dialog>: it brings the modal focus trap, Esc-to-close and the
   top-layer stacking with it, none of which is worth reimplementing here. It
   is raised, like the corner tiles: lighter than a card, with their shadow. */
dialog{border:0;border-radius:var(--r-raised);
  background:var(--float);
  color:var(--text);padding:0;max-width:min(calc(92vw / var(--z, 1)),400px);width:100%;
  box-shadow:var(--float-shadow)}
dialog::backdrop{background:var(--scrim)}
/* It rises into place over a fading backdrop, and sinks away the same way when
   it closes (closeModal holds the close until that has played). */
dialog[open]{animation:dlg-in var(--move) var(--ease)}
dialog[open]::backdrop{animation:dlg-fade var(--move) var(--ease)}
dialog.closing{animation:dlg-out var(--quick) var(--leave) forwards}   /* closeModal waits for it */
dialog.closing::backdrop{animation:dlg-fade-out var(--quick) var(--leave) forwards}
@keyframes dlg-in{from{opacity:0;transform:translateY(24px) scale(.98)}}
@keyframes dlg-out{to{opacity:0;transform:translateY(16px) scale(.98)}}
@keyframes dlg-fade{from{opacity:0}}
@keyframes dlg-fade-out{to{opacity:0}}
@media (prefers-reduced-motion:reduce){
  dialog[open]{animation-name:dlg-fade}dialog.closing{animation-name:dlg-fade-out}}
dialog .body{padding:22px 20px 0}
dialog h2{margin:0 0 6px;font-size:var(--f-name);line-height:24px;font-weight:600;letter-spacing:-.02em}
dialog p{margin:0;color:color-mix(in srgb,var(--soft) 80%,var(--text));font-size:var(--f-text);line-height:1.5}
dialog p strong{color:var(--text);font-weight:600}
dialog p.err{margin-top:8px;font-size:var(--f-fact);color:color-mix(in srgb,var(--ember) 60%,var(--text))}
dialog input[aria-invalid=true]{background:color-mix(in srgb,var(--ember) 18%,var(--well))}
dialog input{width:100%;margin-top:14px;height:50px;padding:0 16px;
  font-family:inherit;font-size:var(--f-name);font-weight:500;color:var(--text);
  background:var(--well);
  border:0;border-radius:var(--r-well);outline:none;
  transition:box-shadow var(--quick) var(--ease)}
dialog input::placeholder{color:color-mix(in srgb,var(--soft) 85%,var(--text))}
dialog input:focus{outline:none;box-shadow:0 0 0 2px var(--rose)}
/* Two equal capsules across the foot, the one that acts on the right. */
dialog .actions{display:flex;gap:10px;padding:20px}
dialog .actions button{flex:1;height:50px;padding:0 18px;border-radius:var(--r-pill);
  cursor:pointer;touch-action:manipulation;
  font-size:var(--f-text);font-weight:600;letter-spacing:-.01em;
  color:var(--text);background:rgba(var(--lift),.1);border:0;
  transition:background var(--quick) var(--ease),--dip var(--press) var(--ease)}
@media (hover:hover) and (pointer:fine){
dialog .actions button:hover{background:rgba(var(--lift),.16)}}
dialog .actions button.go{color:var(--on-rose);background:var(--rose)}
@media (hover:hover) and (pointer:fine){
dialog .actions button.go:hover{background:color-mix(in srgb,var(--rose) 88%,var(--text))}}
/* The confirming button in the stop dialog, which is a different thing from
   the Stop in a row: by the time it is on screen the warning has been read and
   this is the press that does it. That one is solid. */
dialog .actions button.danger{color:#190D07;background:color-mix(in srgb,var(--ember) 93%,#fff)}
@media (hover:hover) and (pointer:fine){
dialog .actions button.danger:hover{background:color-mix(in srgb,var(--ember) 88%,#fff)}}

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
  #find{max-width:380px}
  #list{gap:12px;grid-template-columns:repeat(auto-fill,minmax(340px,1fr))}
  .row{padding:15px 17px}
}

@media (min-width:860px){
  .wrap{max-width:1440px}
  #find{max-width:440px}
  #list{gap:14px;grid-template-columns:repeat(auto-fill,minmax(380px,1fr))}

  .row{padding:17px 19px}
  /* Reaching for a card lightens it rather than lifting it: a tile that rises
     under the pointer says it can be pressed when, on a stopped one, only the
     button inside it can. */
  @media (hover:hover) and (pointer:fine){
  .row:hover{background:var(--card-hi)}}

  /* Wide screens: the stopped ones fill the columns as short tiles. */
  .row.compact{grid-column:auto;padding-top:12px;padding-bottom:12px}
}
/* An iPad held sideways and anything wider: three columns, as on a computer
   (two left a 1180px iPad with half as many cards in view), and the page
   fills the width, so the Claude tile stays at the cards' right edge. A big
   monitor or TV keeps these three columns and grows as a whole (the zoom at
   the end). */
@media (min-width:1120px){
  .wrap{max-width:none}
  #list{grid-template-columns:repeat(3,minmax(0,1fr))}
}

/* Touch: a finger has no hover, so the press lightens the card. */
@media (hover:none){
  .row:active{background:var(--card-hi)}
}

@media (prefers-reduced-motion:reduce){
  .field{animation:none}
  button:active:not(:disabled),.row:active,.quota:active,#app:active,#stopall:active{--dip:1!important}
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
/* The Claude app tile owns the bottom-right corner (76px, 14px in). Where the
   stack is wide enough to reach it, the stack sits beside it, in the room left
   of the tile and level with it, so nothing covers an alert's buttons (a
   sign-in card's Sign in once went under it). Lifting the stack above the tile
   instead left the card floating halfway up a phone screen. A single card is
   centred on the tile's height; more than one grow upward from its bottom. */
@media (max-width:940px){
#floats{bottom:calc(14px + env(safe-area-inset-bottom));min-height:76px;justify-content:center;
  padding-right:calc(14px + 76px + 10px + env(safe-area-inset-right))}}
@media (max-width:940px){html.ios-home #floats{bottom:14px}}
/* In a browser tab the tiles stand higher, clear of the version badge, and the stack with them. */
@media (max-width:699px){
#floats{bottom:calc(32px + env(safe-area-inset-bottom))}
html.ios-app #floats{bottom:14px}}
/* Beside the tile the lowest card is its twin: the same height, and the same
   outer curve mirrored, so the pair run along the bottom of the screen. */
@media (max-width:940px){
#pushask:has(+ #signin:empty + #alerts:empty) .alert,
#signin:has(+ #alerts:empty) .alert,#alerts .alert:last-child{min-height:76px;border-bottom-left-radius:48px}}
/* With Stop all in the other corner the stack sits between the two tiles, and
   its lowest card is no longer on the screen's curve. */
@media (max-width:940px){
body:has(#stopall:not(.off)) #floats{padding-left:calc(14px + 76px + 10px + env(safe-area-inset-left))}
body:has(#stopall:not(.off)) #pushask:has(+ #signin:empty + #alerts:empty) .alert,
body:has(#stopall:not(.off)) #signin:has(+ #alerts:empty) .alert,
body:has(#stopall:not(.off)) #alerts .alert:last-child{border-bottom-left-radius:var(--r-card)}}

/* Launch failures are pinned, not toasted. A resume can take a minute and a
   half to be declared dead, by which point the phone that started it is in a
   pocket — a message that fades after six seconds is a message nobody reads.
   These sit at the bottom until the × is pressed, and pressing it drops the
   record on the server so a reload does not resurrect it. They are last in the
   stack, so they stay glued to the bottom edge and a toast appearing above
   them does not shift them under a thumb already reaching for the ×.

   Raised like the tiles beside them, tinted in the colour of what is wrong, with
   its dot in front. */
#alerts{width:100%;display:flex;flex-direction:column;gap:8px;align-items:stretch}
#alerts:empty{display:none}
.alert{pointer-events:auto;width:100%;
  display:flex;gap:12px;align-items:center;
  --a:var(--ember);
  padding:13px 13px 13px 17px;border-radius:var(--r-card);
  font-size:var(--f-fact);font-weight:500;line-height:1.45;color:var(--text);
  background:color-mix(in srgb,var(--a) var(--tinted,var(--notice)),var(--float));
  box-shadow:var(--float-shadow)}
.alert:not(:has(>.key))::before{content:'';flex:none;width:8px;height:8px;border-radius:50%;background:var(--a)}
.alert .body{flex:1;min-width:0}
/* Between the two corner tiles there is no room for the words and a button side by
   side (they stood one word to a line): the button goes under them. */
.alert:has(>button.go){flex-wrap:wrap}
.alert:has(>button.go)>.body{flex:1000 1 130px}
.alert:has(>button.go)>button.go{flex:1 0 auto}
.alert .who{font-weight:600}
.alert .what{color:color-mix(in srgb,var(--soft) 45%,var(--text))}
.alert button{flex:none;width:28px;height:28px;display:grid;place-items:center;
  position:relative;background:none;border:0;color:color-mix(in srgb,var(--soft) 80%,var(--text));font-size:var(--f-name);line-height:1;
  cursor:pointer;border-radius:50%;
  transition:background var(--quick) var(--ease),--dip var(--press) var(--ease)}
/* The × keeps its size and takes a finger's 44. */
.alert button:not(.go)::before{content:'';position:absolute;inset:-8px}
@media (hover:hover) and (pointer:fine){
.alert button:not(.go):hover{background:rgba(var(--lift),.1)}}

/* Claude's sign-in, pinned like a launch failure because it is the same kind
   of news: nothing starts until it is dealt with. Tinted ember once
   signed out; while it only ends soon it is plain, a heads-up rather than a fault.
   Pressing Sign in turns the card into the two steps: open the sign-in page,
   paste back the code it shows. */
#signin{width:100%;display:flex;flex-direction:column;container-type:inline-size}
#signin:empty{display:none}
/* Beside the Claude tile the sign-in card and the tile are one shape: the card runs on under the
   logo, which says whose sign-in it is, and the logo still opens the Claude app. It steps away and comes
   back with the tiles, except while a code is being pasted: then the card and its logo stay. */
@media (max-width:699px){
#signin:has(+ #alerts:empty) .alert{width:calc(100% + 86px);margin-right:-86px;padding-right:76px;
  border-bottom-right-radius:48px}
#pushask:has(+ #signin:not(:empty) + #alerts:empty){width:calc(100% + 86px);margin-right:-86px}
#signin,#pushask{transition:transform var(--move) var(--ease),opacity var(--quick) var(--ease),visibility 0s}
#signin.away:not(:has(.steps)),#pushask.away{transform:translateY(calc(100% + 20px + env(safe-area-inset-bottom)));
  opacity:0;visibility:hidden;
  transition:transform var(--quick) var(--leave),opacity var(--quick) var(--leave),visibility 0s linear var(--quick)}
html:root:has(#signin .steps) #app{transform:none;opacity:1;pointer-events:auto;visibility:visible}}
@media (max-width:699px) and (prefers-reduced-motion:reduce){
#signin,#pushask,#signin.away:not(:has(.steps)),#pushask.away{transition:none}}
@media (max-width:699px),(orientation:landscape) and (min-width:560px) and (max-width:1000px) and (max-height:480px){
#signin:has(+ #alerts:empty) .alert>.key{display:none}
html:root:has(#signin:not(:empty) + #alerts:empty) #app{background:none;box-shadow:none}
@media (hover:hover) and (pointer:fine){
html:root:has(#signin:not(:empty) + #alerts:empty) #app:hover{background:rgba(var(--lift),.1)}}}
/* The offer to turn notifications on: the words, Turn on, and a × that puts it away for a week. */
#pushask{width:100%;container-type:inline-size}
#pushask:empty{display:none}
/* Between the corner tiles both cards say it in a word or two, so they stay one row, as tall as the tiles.
   By the room the card itself has, not the screen: with Stop all gone the sign-in's full words fit again. */
.alert .short{display:none}
@container (max-width:479px){#signin .what{display:none}}
@container (max-width:279px){
#signin .full{display:none}
#signin .short{display:inline}
#signin .alert:has(>button.go){gap:8px}
#signin .alert:has(>button.go)>.body{flex:1 1 48px}
#signin .alert:has(>button.go)>button.go{flex:none}
#signin .alert>button.go:disabled{padding:0 6px}}
@container (max-width:194px){
.alert:has(>button.go)>.key{display:none}
#signin .alert:has(>button.go){padding-left:13px}}
@container (max-width:319px){
#pushask .full{display:none}
#pushask .short{display:inline}
#pushask .alert{gap:8px;flex-wrap:nowrap}
#pushask .alert:has(>.go)>.body{display:none}
#pushask .alert>.go{padding:0 8px}}
.alert.soon{--a:color-mix(in srgb,var(--ember) 40%,var(--soft));--tinted:0%}
.alert.memlow{--a:var(--amber);--tinted:12%}
.alert>.key{flex:none;width:18px;height:18px;align-self:center;
  fill:none;stroke:var(--a);stroke-width:1.6;stroke-linecap:round;stroke-linejoin:round}
.alert>.key.logo{width:22px;height:22px;fill:color-mix(in srgb,var(--rose) 84%,var(--text));stroke:none}
.alert:has(.steps)>.key{align-self:flex-start;margin-top:1px}
/* With the steps open the × sits up beside the title, so the code field gets
   the whole width (beside the Claude tile on a phone there is little to spare). */
.alert:has(.steps){position:relative}
.alert:has(.steps)>.x{position:absolute;top:8px;right:8px}
.alert button.go,.alert a.go{flex:none;width:auto;height:44px;padding:0 14px;
  display:inline-flex;align-items:center;justify-content:center;
  border-radius:var(--r-pill);font-size:var(--f-text);font-weight:600;letter-spacing:-.01em;text-decoration:none;
  color:var(--on-rose);background:var(--rose);
  touch-action:manipulation}
.alert a.go.out{flex:1;color:var(--text);background:rgba(var(--lift),.1)}
.alert button.go:disabled{opacity:.55;cursor:default}
@media (hover:hover) and (pointer:fine){
.alert a.go.out:hover{background:rgba(var(--lift),.16)}}
.alert a.go{scale:var(--dip)}
.alert button.go:active:not(:disabled),.alert a.go:active{--dip:.97}
.alert .steps{display:flex;flex-direction:column;gap:9px;margin-top:9px}
.alert .step{display:flex;align-items:center;gap:9px;min-width:0}
.alert .step>b{flex:none;width:20px;height:20px;display:grid;place-items:center;
  border-radius:50%;font-size:var(--f-unit);font-weight:600;color:var(--text);
  background:rgba(var(--lift),.08)}
.alert .step input{flex:1;min-width:0;height:44px;padding:0 14px;border-radius:var(--r-well);
  font:inherit;font-size:var(--f-name);font-weight:500;color:var(--text);
  background:var(--well);border:0;outline:0}
.alert .step input:focus{box-shadow:0 0 0 2px var(--rose)}
.alert .step input::placeholder{color:color-mix(in srgb,var(--soft) 80%,var(--text))}

/* The transient toast. Shrink-wrapped around its text and centred, so it reads
   as a passing message rather than another card — the pinned alerts below it
   are the ones sized like rows. It is deliberately colourless when it works:
   it is information, not a state something reached. */
#msg{pointer-events:auto;max-width:100%;
  padding:13px 18px;border-radius:var(--r-card);
  font-size:var(--f-fact);font-weight:500;line-height:1.45;color:var(--text);
  background:var(--float);
  box-shadow:var(--float-shadow);display:none}
#msg.bad{color:color-mix(in srgb,var(--ember) 50%,var(--text));
  background:color-mix(in srgb,var(--ember) 16%,var(--float))}
/* Alone beside the corner tiles it is one of the row: their height, the whole room
   between them, and its words in the middle. Three lines fit (at 402px wide about
   75 letters), so keep a message shorter than that. Over a pinned card it stays small. */
@media (max-width:940px){
#msg:has(+ #pushask:empty + #signin:empty + #alerts:empty){width:100%;min-height:76px;
  padding:8px 14px;align-content:center;text-align:center;text-wrap:balance;overflow-wrap:anywhere;
  border-bottom-left-radius:48px}
body:has(#stopall:not(.off)) #msg:has(+ #pushask:empty + #signin:empty + #alerts:empty){border-bottom-left-radius:var(--r-card)}}


/* ── Faint shapes where the content will appear, until the first answer, with a soft shine sweeping across ──
   The same block as every other osmosis app (.ghost, the name the shared opening script waits for while it is on screen); the shapes sit in the page's real classes, so nothing moves when the content arrives. */
.ghost { display: contents; pointer-events: none; }
i.g { display: block; position: relative; overflow: hidden; width: var(--w, 100%); height: var(--h, 14px); border-radius: 999px;
    background: color-mix(in srgb, currentColor 9%, transparent); }
/* The shine is a sheet three bars wide slid across by a transform, so it runs on the graphics chip
   and keeps gliding while the page is busy loading. */
i.g::after { content: ""; position: absolute; top: 0; bottom: 0; left: -200%; width: 300%;
    background: linear-gradient(100deg, transparent 30%, color-mix(in srgb, currentColor 9%, transparent) 50%, transparent 70%);
    animation: ghost 1.6s linear infinite; }
@keyframes ghost { to { transform: translateX(66.667%); } }
@media (prefers-reduced-motion: reduce) { i.g::after { animation: none; } }

/* ── a wide screen: a tablet either way up, a computer ────────────────────
   No thumb to reach for and a header with room in it, so the Claude app and
   Stop all stand beside + New. In the corners they lay over the cards, on a
   Resume button more often than not. "html:root" because the home-screen rules
   near the top are as strong. */
@media (min-width:1001px),(min-width:700px) and (min-height:481px){
  .mark{line-height:44px}   /* as tall as the buttons, so they share one centre line */
  #new{width:92px;justify-content:center;padding:0}
  html:root #app,html:root #stopall{bottom:auto;height:44px;border-radius:var(--r-pill);box-shadow:var(--card-shadow);
    top:calc(clamp(20px,4vw,44px) + env(safe-area-inset-top))}
  /* An iPad's home-screen app held upright: the header starts lower there (the rule by
     the header), and the two stood 19px above + New. */
  html.ios-app #app,html.ios-app #stopall{
    top:calc(clamp(20px,4vw,44px) + max(env(safe-area-inset-top),var(--safe-top-last,0px)) + 1.75rem)}
  html:root #app{width:44px;right:calc(clamp(14px,3.4vw,40px) + 92px + 8px + env(safe-area-inset-right))}
  #app svg{width:26px;height:26px}
  html:root #stopall{width:112px;left:auto;flex-direction:row;gap:8px;font-size:var(--f-text);
    right:calc(clamp(14px,3.4vw,40px) + 92px + 8px + 44px + 8px + env(safe-area-inset-right))}
  #stopall svg{width:15px;height:15px}
  /* Nothing scrolls under them, so they stay put; Stop all still goes when it has nothing to stop. */
  #app.away,#stopall.away:not(.off){transform:none;opacity:1;pointer-events:auto;visibility:visible}
  #stopall.off{transform:none}
  #page{padding-bottom:max(calc(48px + env(safe-area-inset-bottom)),calc(var(--pinned-room,0px) + 16px))}
  #floats,body:has(#stopall:not(.off)) #floats{padding:0 14px;min-height:0}
  #pushask:has(+ #signin:empty + #alerts:empty) .alert,
  #signin:has(+ #alerts:empty) .alert,#alerts .alert:last-child{min-height:0;border-bottom-left-radius:var(--r-card)}
  #msg:has(+ #pushask:empty + #signin:empty + #alerts:empty){width:auto;min-height:0;padding:13px 18px;
    border-bottom-left-radius:var(--r-card)}
}

/* ── a phone held sideways ────────────────────────────────────────────────
   Wide and very short, held in two hands and mostly tapped with the right
   thumb. Stacked, the name, the rings and the search filled the screen and one
   card showed. So what is looked at stands on the left (name, search, rings),
   the cards fill the middle, and the buttons stand in a column at the right
   edge: the Claude app lowest, + New over it, Stop all at the top, away from
   where the thumb rests. Last in the sheet, so it wins over the widths above. */
@media (orientation:landscape) and (min-width:560px) and (max-width:1000px) and (max-height:480px){
  html:root .wrap{position:absolute;top:0;bottom:0;height:auto;width:auto;max-width:none;margin:0;
    left:max(14px,env(safe-area-inset-left));right:max(14px,env(safe-area-inset-right));
    display:grid;grid-template-columns:280px minmax(0,1fr) 60px;grid-template-rows:auto auto auto minmax(0,1fr);
    column-gap:14px}
  header{display:contents}
  .head{grid-area:1/1;padding-top:12px}
  .mark{line-height:32px}
  #find{grid-area:2/1;margin-top:8px;max-width:none;height:44px}
  .quota,.ghost .quota{grid-area:3/1;margin-top:10px}
  .quota .rings{padding:12px 4px}
  #page{grid-area:1/2/-1/3;margin:0;
    padding:12px 0 max(calc(16px + env(safe-area-inset-bottom)),calc(var(--pinned-room,0px) + 16px))}
  #list{gap:8px;grid-template-columns:minmax(0,1fr)}
  .row{padding:12px 16px}
  .row.compact{grid-column:1/-1;padding-top:9px;padding-bottom:9px}
  .tools{grid-area:1/3/-1/4;align-self:end;margin-bottom:calc(10px + 60px + 10px + env(safe-area-inset-bottom))}
  #new{width:60px;height:60px;padding:0;justify-content:center}
  html:root #app,html:root #stopall{width:60px;height:60px;left:auto;right:max(14px,env(safe-area-inset-right));
    border-radius:var(--r-pill);box-shadow:none}
  html:root #app{bottom:calc(10px + env(safe-area-inset-bottom))}
  #app svg{width:32px;height:32px}
  html:root #stopall{top:12px;bottom:auto;gap:3px}
  #stopall svg{width:17px;height:17px}   /* so both words fit across a circle */
  #app.away,#stopall.away:not(.off){transform:none;opacity:1;pointer-events:auto;visibility:visible}
  #stopall.off{transform:none}
  /* Messages stand over the foot of the cards, never over the buttons. */
  html:root #floats,html:root body:has(#stopall:not(.off)) #floats{min-height:0;max-width:none;margin:0;padding:0;
    left:calc(max(14px,env(safe-area-inset-left)) + 280px + 14px);
    right:calc(max(14px,env(safe-area-inset-right)) + 60px + 14px);
    bottom:calc(10px + env(safe-area-inset-bottom))}
  #pushask:has(+ #signin:empty + #alerts:empty) .alert,
  #signin:has(+ #alerts:empty) .alert,#alerts .alert:last-child{min-height:0;border-bottom-left-radius:var(--r-card)}
  #msg:has(+ #pushask:empty + #signin:empty + #alerts:empty){width:auto;min-height:0;padding:13px 18px;
    border-bottom-left-radius:var(--r-card)}
  /* The sign-in card takes in the Claude button here too (the rule by #signin). */
  #signin:has(+ #alerts:empty) .alert{width:calc(100% + 74px);margin-right:-74px;padding-right:66px;
    border-bottom-right-radius:var(--r-card)}
  #signin:has(+ #alerts:empty) .alert:not(:has(.steps)){padding-top:8px;padding-bottom:8px}
  #pushask:has(+ #signin:not(:empty) + #alerts:empty){width:100%;margin-right:0}
  /* A question by the thumb; the one with a field at the top, over the keyboard. */
  dialog{margin:auto max(14px,env(safe-area-inset-right)) calc(10px + env(safe-area-inset-bottom)) auto;
    max-height:calc(100dvh - 20px - env(safe-area-inset-bottom));overflow:auto}
  #newdlg{margin-top:10px;margin-bottom:auto}
  dialog .body{padding-top:16px}
  dialog .actions{padding:14px 20px 16px}
  #newtitle{margin-top:6px}
}
/* Big monitors and TVs: the page grows as a whole to fill the screen. Under zoom,
   vw and vh still measure the real screen, so any size taken straight from them is divided by --z. */
html{--z:1}
@media (min-width:1800px) and (min-height:1000px){html{zoom:1.25;--z:1.25}}
@media (min-width:2160px) and (min-height:1200px){html{zoom:1.5;--z:1.5}}
@media (min-width:2520px) and (min-height:1400px){html{zoom:1.75;--z:1.75}}
@media (min-width:2880px) and (min-height:1600px){html{zoom:2;--z:2}}
@media (min-width:3600px) and (min-height:2000px){html{zoom:2.5;--z:2.5}}
</style>
<div class="field" id="field"></div>
<div class="wrap">
<header>
  <div class="head">
    <h1 class="mark" id="mark">Sessions</h1>
  </div>
  <div class="tools">
    <button id="new" class="outline add" title="Start a new session">+ New</button>
  </div>
</header>
<div class="ghost" id="quotaskel" aria-hidden="true"><div class="quota"><i class="g" style="--w:52px;--h:10px"></i></div></div>
<section class="quota open" id="quota" hidden>
  <div class="qhw"><div><button type="button" class="qh" id="quota-head" aria-expanded="true" aria-controls="quota-body"><span class="qc" id="quota-chips"></span></button></div></div>
  <div class="qb" id="quota-body"><div class="qi"><usage-rings class="rings" id="rings" fit></usage-rings></div></div>
</section>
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
<main id="page">
  <div id="list"><div class="ghost" aria-hidden="true"><i class="g" style="--w:78px;--h:14px;margin:4px 0 3px;grid-column:1/-1"></i><div class="row"><span class="dot"></span><i class="g" style="grid-area:title;--w:45%;--h:14px;margin:3px 0"></i><div class="facts"><i class="g" style="--w:40px;--h:12px;margin:4px 46px 4px 0"></i><i class="g" style="--w:46px;--h:12px"></i></div><div class="gauge"></div><i class="g" style="grid-area:num;--w:76px;--h:15px;margin:12px 0 0 12px"></i><i class="g" style="grid-area:btn;--w:92px;--h:36px;margin-left:14px"></i></div><i class="g" style="--w:78px;--h:14px;margin:30px 0 3px;grid-column:1/-1"></i><div class="row compact"><span class="dot"></span><i class="g" style="grid-area:title;--w:52%;--h:12px;margin:3px 0"></i><div class="facts"><i class="g" style="--w:64px;--h:12px;margin:4px 0"></i></div><i class="g" style="grid-area:num;--w:30px;--h:12px;margin:0 12px"></i><div class="gauge"></div><i class="g" style="grid-area:btn;--w:92px;--h:36px"></i></div><div class="row compact"><span class="dot"></span><i class="g" style="grid-area:title;--w:38%;--h:12px;margin:3px 0"></i><div class="facts"><i class="g" style="--w:64px;--h:12px;margin:4px 0"></i></div><i class="g" style="grid-area:num;--w:30px;--h:12px;margin:0 12px"></i><div class="gauge"></div><i class="g" style="grid-area:btn;--w:92px;--h:36px"></i></div><div class="row compact"><span class="dot"></span><i class="g" style="grid-area:title;--w:60%;--h:12px;margin:3px 0"></i><div class="facts"><i class="g" style="--w:64px;--h:12px;margin:4px 0"></i></div><i class="g" style="grid-area:num;--w:30px;--h:12px;margin:0 12px"></i><div class="gauge"></div><i class="g" style="grid-area:btn;--w:92px;--h:36px"></i></div><div class="row compact"><span class="dot"></span><i class="g" style="grid-area:title;--w:45%;--h:12px;margin:3px 0"></i><div class="facts"><i class="g" style="--w:64px;--h:12px;margin:4px 0"></i></div><i class="g" style="grid-area:num;--w:30px;--h:12px;margin:0 12px"></i><div class="gauge"></div><i class="g" style="grid-area:btn;--w:92px;--h:36px"></i></div><div class="row compact"><span class="dot"></span><i class="g" style="grid-area:title;--w:56%;--h:12px;margin:3px 0"></i><div class="facts"><i class="g" style="--w:64px;--h:12px;margin:4px 0"></i></div><i class="g" style="grid-area:num;--w:30px;--h:12px;margin:0 12px"></i><div class="gauge"></div><i class="g" style="grid-area:btn;--w:92px;--h:36px"></i></div></div></div><div id="empty" hidden>No sessions yet.</div>
</main>
</div>
<dialog id="newdlg">
  <form method="dialog">
    <div class="body">
      <h2>New session</h2>
      <input id="newtitle" maxlength="60" placeholder="What it’s for, e.g. Cart fixes"
             autocomplete="off" autocapitalize="words" spellcheck="false" enterkeyhint="go"
             aria-describedby="newerr">
      <p id="newerr" class="err" role="alert" hidden></p>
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

<a id="app" href="claude://code" title="Open the Claude app"
   aria-label="Open the Claude app"><svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><path d="m4.7144 15.9555 4.7174-2.6471.079-.2307-.079-.1275h-.2307l-.7893-.0486-2.6956-.0729-2.3375-.0971-2.2646-.1214-.5707-.1215-.5343-.7042.0546-.3522.4797-.3218.686.0608 1.5179.1032 2.2767.1578 1.6514.0972 2.4468.255h.3886l.0546-.1579-.1336-.0971-.1032-.0972L6.973 9.8356l-2.55-1.6879-1.3356-.9714-.7225-.4918-.3643-.4614-.1578-1.0078.6557-.7225.8803.0607.2246.0607.8925.686 1.9064 1.4754 2.4893 1.8336.3643.3035.1457-.1032.0182-.0728-.164-.2733-1.3539-2.4467-1.445-2.4893-.6435-1.032-.17-.6194c-.0607-.255-.1032-.4674-.1032-.7285L6.287.1335 6.6997 0l.9957.1336.419.3642.6192 1.4147 1.0018 2.2282 1.5543 3.0296.4553.8985.2429.8318.091.255h.1579v-.1457l.1275-1.706.2368-2.0947.2307-2.6957.0789-.7589.3764-.9107.7468-.4918.5828.2793.4797.686-.0668.4433-.2853 1.8517-.5586 2.9021-.3643 1.9429h.2125l.2429-.2429.9835-1.3053 1.6514-2.0643.7286-.8196.85-.9046.5464-.4311h1.0321l.759 1.1293-.34 1.1657-1.0625 1.3478-.8804 1.1414-1.2628 1.7-.7893 1.36.0729.1093.1882-.0183 2.8535-.607 1.5421-.2794 1.8396-.3157.8318.3886.091.3946-.3278.8075-1.967.4857-2.3072.4614-3.4364.8136-.0425.0304.0486.0607 1.5482.1457.6618.0364h1.621l3.0175.2247.7892.522.4736.6376-.079.4857-1.2142.6193-1.6393-.3886-3.825-.9107-1.3113-.3279h-.1822v.1093l1.0929 1.0686 2.0035 1.8092 2.5075 2.3314.1275.5768-.3218.4554-.34-.0486-2.2039-1.6575-.85-.7468-1.9246-1.621h-.1275v.17l.4432.6496 2.3436 3.5214.1214 1.0807-.17.3521-.6071.2125-.6679-.1214-1.3721-1.9246L14.38 17.959l-1.1414-1.9428-.1397.079-.674 7.2552-.3156.3703-.7286.2793-.6071-.4614-.3218-.7468.3218-1.4753.3886-1.9246.3157-1.53.2853-1.9004.17-.6314-.0121-.0425-.1397.0182-1.4328 1.9672-2.1796 2.9446-1.7243 1.8456-.4128.164-.7164-.3704.0667-.6618.4008-.5889 2.386-3.0357 1.4389-1.882.929-1.0868-.0062-.1579h-.0546l-6.3385 4.1164-1.1293.1457-.4857-.4554.0608-.7467.2307-.2429 1.9064-1.3114Z"/></svg></a>
<button id="stopall" class="off" type="button" title="Stop every running session"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="4" width="16" height="16" rx="4" fill="currentColor"/></svg><span>Stop all</span></button>
<div id="floats"><div id="msg"></div><div id="pushask"></div><div id="signin"></div><div id="alerts"></div></div>
<div id="osmosis-ver" data-src="/version.json">__OSMOSIS_VERSION__</div>
<script>document.write('<script src="' + osmosisRoot + '/osmosis-badge.js"><\/script>');</script>
<script>(function () { var s = document.createElement('script'); s.src = osmosisRoot + '/osmosis-fit.js'; s.defer = true; document.head.appendChild(s); })();</script>
<script>
const list = document.getElementById('list');
const stopTile = document.getElementById('stopall');
stopTile.onclick = () => stopAll();
const msgEl = document.getElementById('msg');
let busy = false, timer = null;
// The last list the server sent, so a click can repaint from it immediately
// instead of waiting for the next poll to come back.
let lastSessions = [];

const calm = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
// Moves, fades or grows one element by the registered numbers at the top of the styles (which say why): x and y in px,
// show from 0 to 1, size. The styles it needs are on the element only while it runs. An iPhone moves by the real
// transform: it never blinks there, and runs smoothly beside a busy page, which a number does not.
const SMOOTH = CSS.supports('-webkit-touch-callout', 'none');
const PAINT = {x: ['--slide-x', 'px'], y: ['--slide-y', 'px'], show: ['--show', ''], size: ['--dip', '']};
function paintMove(el, frames, opts) {
  if (el._paint) { el._paint.cancel(); for (const k in el._paint.use) el.style[k] = ''; }
  const has = k => frames.some(f => k in f), use = {};
  if (has('x') || has('y')) use.translate = 'var(--slide-x) var(--slide-y)';
  if (has('show')) use.opacity = 'var(--show)';
  if (has('size')) use.scale = 'var(--dip)';
  if (!SMOOTH) Object.assign(el.style, use);
  const a = el._paint = el.animate(frames.map(f => {
    const out = {};
    if (SMOOTH) {
      if (use.translate) out.translate = (f.x || 0) + 'px ' + (f.y || 0) + 'px';
      if (use.opacity) out.opacity = f.show;
      if (use.scale) out.scale = f.size;
      return out;
    }
    for (const k in PAINT) if (k in f) out[PAINT[k][0]] = f[k] + PAINT[k][1];
    return out;
  }), opts);
  a.use = SMOOTH ? {} : use;
  const clear = () => {
    if (el._paint !== a) return;
    el._paint = null;
    for (const k in a.use) el.style[k] = '';
  };
  a.addEventListener('cancel', clear);
  if (opts.fill !== 'forwards') a.addEventListener('finish', clear);
  return a;
}
function toast(text, bad) {
  msgEl.textContent = text;
  msgEl.classList.toggle('bad', !!bad);
  clearTimeout(msgEl._t);
  // It rises in when it appears (a new message over a showing one just
  // changes its text) and fades out when its time is up.
  if (msgEl._out) { msgEl._out.cancel(); msgEl._out = null; }
  if (msgEl.style.display !== 'block') {
    msgEl.style.display = 'block';
    paintMove(msgEl, calm() ? [{show: 0}, {show: 1}] : [{show: 0, y: 10}, {show: 1, y: 0}],
              {duration: 280, easing: 'cubic-bezier(.2,.8,.2,1)'});
  }
  msgEl._t = setTimeout(() => {
    const out = msgEl._out = paintMove(msgEl, [{show: 1}, {show: 0}],
                                         {duration: 180, easing: 'cubic-bezier(.4,0,1,1)', fill: 'forwards'});
    out.onfinish = () => { msgEl.style.display = 'none'; out.cancel(); msgEl._out = null; };
  }, 6000);
}

// Every button that changes something posts through here, so a failure reads the same plain way
// everywhere: no connection, signed out, Sessions restarting, or the server's own reason. It
// never throws. A reply that is not JSON (Caddy's page while a deploy restarts Sessions) used to
// surface as "Request failed: SyntaxError: Unexpected token '<'".
async function post(path, body) {
  let r;
  try {
    r = await fetch(path, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body || {}),
    });
  } catch (e) {
    return {ok: false, message: navigator.onLine === false
      ? 'No connection. Try again once you are back online.'
      : 'Sessions did not answer. Try again in a moment.'};
  }
  // Signed out of the site: the page itself goes to the sign-in, as a poll does.
  if (r.status === 401) {
    setTimeout(() => location.reload(), 1500);
    return {ok: false, message: 'Signed out. Taking you to sign in…'};
  }
  let j = null;
  try { j = await r.json(); } catch (e) { /* not JSON: said below */ }
  if (!j || typeof j !== 'object') {
    return {ok: false, message: r.status >= 500 ? 'Sessions is restarting. Try again in a moment.'
      : 'That did not go through (error ' + r.status + ').'};
  }
  if (!j.ok && !j.message) {
    j.message = r.status === 403 ? 'This sign-in is not allowed to do that.'
      : j.error ? 'That did not go through: ' + j.error + '.' : 'That did not go through.';
  }
  return j;
}

const CLOCK = '<svg viewBox="0 0 12 12" aria-hidden="true"><circle cx="6" cy="6" r="4.9" fill="none" stroke="currentColor" stroke-width="1.3"/>' +
  '<path d="M6 3.4V6l1.8 1.2" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>';

// When the session was last used, from its last reply (not the file's time,
// which the hourly compaction moves). A running session shows it only while it
// sits waiting for you, as "idle 12m"; while it works the time says nothing.
function whenChip(s) {
  // Not while it starts: "29m ago", nothing, then "idle 29m" all passed by
  // under one Starting pill.
  if (s.limit_until || !s.mtime || booting(s)) return '';
  // Nor while it stops: "Stopping" is wider than "Idle", and beside "idle 12m" it pushed the
  // model chip onto a second line, so the card grew 26px under the finger and shoved the
  // cards below it down.
  if (s.live && stopping.has(s.session_id)) return '';
  if (s.live) {
    if (s.status !== 'idle') return '';
    const a = ago(s.mtime);
    // The pill beside it already says Idle, so the time says only how long: "7h", not "idle 7h".
    return '<span class="when" title="Since its last reply">' + CLOCK +
      (a === 'just now' ? 'now' : a.replace(' ago', '')) + '</span>';
  }
  return '<span class="when" title="Last reply">' + CLOCK + ago(s.mtime) + '</span>';
}

const SQUEEZE = '<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M3 1.8l3 3 3-3M3 10.2l3-3 3 3" ' +
  'fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>';

// How many times a running session compacted by itself in the last hour, only
// once it has: 3 in an hour give it a bigger window.
function compactChip(s) {
  const n = s.compacts_hour;
  if (!s.live || s.helper || !n) return '';
  return '<span class="squeeze" title="Compacted by itself ' + n + (n === 1 ? ' time' : ' times') +
    ' in the last hour. 3 in an hour give it a bigger window.">' + SQUEEZE + n + '\u00d7' +
    '<span class="word"> compacted</span></span>';
}

function ago(ts) {
  if (!ts) return '';
  const m = Math.max(0, (Date.now() / 1000 - ts) / 60);
  if (m < 1) return 'just now';
  if (m < 60) return Math.round(m) + 'm ago';
  if (m < 60 * 48) return Math.round(m / 60) + 'h ago';
  return Math.round(m / 1440) + 'd ago';
}

function esc(t) {
  const d = document.createElement('div');
  d.textContent = t;
  return d.innerHTML;
}

// The window a session runs in: 200k, unless it was given more for a big task.
// One number per card, so the text label and the gauge can never disagree
// about what counts as full.
const CTX_MAX = 200000;
const ctxMax = s => s.ctx_max || CTX_MAX;
function ctxTone(n, max) {
  if (n >= max) return 'over';
  if (n >= max * 0.7) return 'fill';
  return 'ok';
}

// The card's hero: how much of the window this session has already spent. -1 is
// a session that has been compacted and 0 is one that has not said yet: neither
// is a quantity. A compacted one shows about what it will carry (`after`), from
// the size the compaction recorded, until its next reply gives the real figure.
function ctxHero(n, max, after) {
  if (n === -1 && after) return '<div class="ctxbig compacted" title="Compacted: about ' + Math.round(after / 1000) +
    'k when it carries on. Its next reply gives the exact size.">' + SQUEEZE + '<span>~' + Math.round(after / 1000) + 'k' +
    '<span class="unit">of ' + Math.round(max / 1000) + 'k</span></span></div>';
  if (n === -1) return '<div class="ctxbig compacted" title="Compacted: it starts small">' + SQUEEZE + 'compacted</div>';
  // No reading yet: the slot stays, blank, at the height a figure takes, so the card keeps its size.
  if (!n) return '<div class="ctxbig none" aria-hidden="true">\u00a0</div>';
  return '<div class="ctxbig ' + ctxTone(n, max) + '">' + Math.round(n / 1000) + 'k' +
         '<span class="unit">of ' + Math.round(max / 1000) + 'k</span></div>';
}
function ctxGauge(n, max, running, after) {
  const about = n === -1 && after > 0;   // an estimate: the bar is drawn paler
  if (about) n = after;
  const pct = n > 0 ? Math.min(100, n / (max / 100)) : 0;
  // A running card that was just compacted keeps its track, empty: "compacted"
  // alone at the end of a blank line read as a stray word.
  const track = n > 0 || (running && n === -1);
  // No reading is not a reading of zero, so an unknown session gets no track:
  // drawing one would claim a scale that does not apply to it. The space it
  // would have taken stays, so its card still lines up with its neighbours.
  return '<div class="gauge' + (track ? '' : ' none') + '"><i class="' +
         (n > 0 ? ctxTone(n, max) : 'ok') + (about ? ' about' : '') +
         '" style="width:' + pct.toFixed(1) + '%"></i></div>';
}

// Rebuilt from the server's list on every poll, but only when it has actually
// changed: re-creating the nodes each time would fight the user for the × and
// restart the entry animation every five seconds.
let alertSig = '';
// While memory is full a resume would be refused, so say so before it is
// tried, and name the heaviest running session: the one worth stopping.
// It has no ×: it goes by itself once there is room again.
function memoryAlert(low, sessions) {
  if (!low) return [];
  const heavy = sessions.filter(s => s.live && s.rss_mb)
    .sort((a, b) => b.rss_mb - a.rss_mb)[0];
  return [{key: 'memory', fixed: true, title: 'Memory is full',
    message: 'stop a session before resuming one' +
      // Rounded to 0.1 GB, so the card is not rebuilt on every poll's new MB.
      (heavy ? '. Heaviest: ' + (heavy.title || 'untitled') + ', ' +
        (Math.round(heavy.rss_mb / 100) / 10).toFixed(1) + ' GB' : '') + '.'}];
}
function renderAlerts(items) {
  const sig = items.map(a => a.key + '\u0000' + a.message).join('\u0001');
  if (sig === alertSig) return;
  alertSig = sig;
  const box = document.getElementById('alerts');
  box.innerHTML = '';
  for (const a of items) {
    const el = document.createElement('div');
    el.className = 'alert' + (a.fixed ? ' soon memlow' : '');
    const body = document.createElement('div');
    body.className = 'body';
    body.innerHTML = '<span class="who"></span> <span class="what"></span>';
    body.querySelector('.who').textContent = a.title;
    body.querySelector('.what').textContent = '\u2014 ' + a.message;
    el.appendChild(body);
    if (a.fixed) { box.appendChild(el); continue; }
    const x = document.createElement('button');
    x.textContent = '\u00d7';
    x.title = 'Dismiss';
    x.setAttribute('aria-label', 'Dismiss');
    x.onclick = async () => {
      el.remove();
      alertSig = '';   // let the next poll rebuild from whatever is left
      await post('/api/dismiss', {key: a.key});   // it is gone from the page either way
    };
    el.appendChild(x);
    box.appendChild(el);
  }
}

// ----------------------------------------------------------------- sign-in --
//
// Claude's sign-in lasts about a month. The server says how it stands on every
// poll; the card shows only once it ends within three days or has ended (or
// with #signin in the address, to sign in again by choice). While the steps are
// on screen the polls leave the card alone, so the code being pasted is never
// wiped by a repaint.
const CLAUDE_ICON = '<svg class="key logo" viewBox="0 0 24 24" aria-hidden="true">' +
  document.querySelector('#app svg').innerHTML + '</svg>';
// signinPick is a choice made on this page: true shows the card, false hides it
// even while the server warns, null follows the server.
let signinNow = null, signinOpen = false, signinPick = null;

function signinWhen(ends) {
  const h = (ends * 1000 - Date.now()) / 3600000;
  if (h >= 48) return 'in ' + Math.floor(h / 24) + '\u00a0days';
  if (h >= 24) return 'tomorrow';
  if (h >= 2) return 'in ' + Math.floor(h) + '\u00a0hours';
  return 'within the hour';
}

// The same in a word or two, for the card between the corner tiles.
function signinShort(ends) {
  const h = (ends * 1000 - Date.now()) / 3600000;
  if (h >= 48) return 'Ends in ' + Math.floor(h / 24) + '\u00a0days';
  if (h >= 24) return 'Ends in 1\u00a0day';
  if (h >= 2) return 'Ends in ' + Math.floor(h) + 'h';
  return 'Under 1\u00a0hour';
}

function renderSignin(si) {
  if (si !== undefined) signinNow = si;
  if (signinOpen) return;
  const box = document.getElementById('signin');
  const st = signinNow && signinNow.state;
  const show = signinPick !== null ? signinPick
    : st === 'out' || st === 'soon' || location.hash === '#signin';
  const sig = show ? signinPick + ':' + st + ':' + (signinNow && signinNow.ends) + ':' +
    (st === 'soon' ? signinWhen(signinNow.ends) : '') : '';
  if (sig === box._sig) return;
  box._sig = sig;
  box.innerHTML = '';
  if (!show) return;
  const card = document.createElement('div');
  card.className = 'alert' + (st === 'out' ? '' : ' soon');
  card.innerHTML = CLAUDE_ICON + '<div class="body"><span class="who"><span class="full"></span>' +
    '<span class="short"></span></span> <span class="what"></span></div><button class="go" type="button">Sign in</button>';
  card.querySelector('.short').textContent = st === 'out' ? 'Signed out'
    : st === 'soon' ? signinShort(signinNow.ends) : 'Claude';
  card.querySelector('.full').textContent = st === 'out' ? 'Claude is signed out'
    : st === 'soon' ? 'Claude’s sign-in ends ' + signinWhen(signinNow.ends)
    : 'Sign Claude in again';
  card.querySelector('.what').textContent = st === 'out'
    ? '— sessions can’t start until you sign in.' : '';
  const go = card.querySelector('button');
  go.onclick = () => startSignin(go);
  box.appendChild(card);
}

const signinPost = post;

async function startSignin(btn) {
  signinPick = true;
  btn.disabled = true;
  btn.textContent = 'Starting…';
  const j = await signinPost('/api/signin/start');
  if (!j.ok) {
    toast(j.message || 'Could not start the sign-in.', true);
    btn.disabled = false;
    btn.textContent = 'Sign in';
    return;
  }
  signinOpen = true;
  showSigninSteps(j.message);
}

function closeSignin() {
  signinOpen = false;
  document.getElementById('signin')._sig = null;
  renderSignin();
}

function showSigninSteps(url) {
  const box = document.getElementById('signin');
  box.innerHTML = '';
  const card = document.createElement('div');
  card.className = 'alert soon';
  card.innerHTML = CLAUDE_ICON +
    '<div class="body"><span class="who">Sign in to Claude</span>' +
    '<div class="steps">' +
      '<div class="step"><b>1</b><a class="go out" target="_blank" rel="noopener noreferrer">Open sign-in</a></div>' +
      '<form class="step"><b>2</b><input name="code" placeholder="Code" aria-label="Paste the code" ' +
        'autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" enterkeyhint="done">' +
        '<button class="go" type="submit">Done</button></form>' +
    '</div></div>' +
    '<button class="x" type="button" title="Cancel" aria-label="Cancel">×</button>';
  card.querySelector('a').href = url;
  card.querySelector('.x').onclick = () => { signinPick = null; closeSignin(); };
  const form = card.querySelector('form');
  const input = form.querySelector('input');
  const done = form.querySelector('button');
  form.onsubmit = async e => {
    e.preventDefault();
    const code = input.value.trim();
    if (!code) { input.focus(); return; }
    done.disabled = true;
    done.textContent = 'Checking…';
    const j = await signinPost('/api/signin/code', {code});
    if (j.ok) {
      signinNow = {state: 'ok', ends: null};
      signinPick = null;
      if (location.hash === '#signin') history.replaceState(null, '', location.pathname);
      closeSignin();
      toast('Signed in. Claude is good for another month.');
      refresh();
      return;
    }
    toast(j.message || 'The sign-in did not go through.', true);
    // A refused code ends that sign-in on Claude's side; the next try needs a new link.
    closeSignin();
  };
  box.appendChild(card);
}
window.addEventListener('hashchange', () => { signinPick = null; renderSignin(); });
// Room below the list for the pinned cards, kept in step with their size. A
// passing toast is left out, so the list doesn't jump each time one shows.
{
  const pinned = ['pushask', 'signin', 'alerts'].map(id => document.getElementById(id));
  const floats = document.getElementById('floats');
  const fit = () => {
    // Measured in screen pixels; a big screen's zoom (the CSS) lays the page out in larger ones.
    const zoom = document.documentElement.currentCSSZoom || 1;
    const tops = pinned.filter(e => e.childElementCount > 0)
      // Where each card stands, also while it has stepped aside.
      .map(e => floats.getBoundingClientRect().top + e.offsetTop * zoom);
    const room = tops.length ? Math.max(0, Math.round((innerHeight - Math.min(...tops)) / zoom)) : 0;
    document.documentElement.style.setProperty('--pinned-room', room + 'px');
  };
  const ro = new ResizeObserver(fit);
  pinned.forEach(e => ro.observe(e));
  addEventListener('resize', fit);
}
// The page's title shows and hides the card, to sign in again by choice (a new
// key before the old one runs out) or to put a warning away for now.
{
  const mark = document.getElementById('mark');
  mark.onclick = () => {
    const shown = document.getElementById('signin').childElementCount > 0;
    signinPick = !shown;
    signinOpen = false;
    document.getElementById('signin')._sig = null;
    renderSignin();
  };
  mark.addEventListener('touchstart', () => {}, {passive: true});
}

// ----------------------------------------------------------- notifications --
//
// Alerts on the phone, as this app's own notifications. Only a home-screen app can get them on iOS, so a
// browser tab never asks, and neither does the page inside the launcher's frame. With notifications on, each
// open makes sure this phone is still signed up; not decided yet, a card offers Turn on (iOS shows its own
// question only straight after a tap).
{
  const box = document.getElementById('pushask');
  const LATER = 'sessions-push-later', WEEK = 7 * 24 * 3600 * 1000;
  const home = navigator.standalone === true || matchMedia('(display-mode: standalone)').matches;
  const can = home && window.top === window.self &&
    'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
  const bytes = b64 => Uint8Array.from(atob(b64.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0));
  const putAway = () => { try { return Date.now() - Number(localStorage.getItem(LATER) || 0) < WEEK; } catch (_) { return false; } };

  async function subscribe(ready) {
    const reg = await ready;
    const r = await fetch('/api/push/key', {cache: 'no-store'});
    if (!r.ok) throw new Error('no key');
    const key = bytes((await r.json()).key);
    let sub = await reg.pushManager.getSubscription();
    // Signed up with an older key of the server's: nothing would arrive, so sign up again.
    const old = sub && sub.options.applicationServerKey && new Uint8Array(sub.options.applicationServerKey);
    if (old && old.join() !== key.join()) { await sub.unsubscribe(); sub = null; }
    if (!sub) sub = await reg.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: key});
    const s = sub.toJSON();
    const saved = await fetch('/api/push/subscribe', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({endpoint: s.endpoint, p256dh: s.keys.p256dh, auth: s.keys.auth})});
    if (!saved.ok) throw new Error('not saved');
  }

  function ask(ready, failed) {
    const off = Notification.permission === 'denied';
    box.innerHTML = '<div class="alert soon ask"><svg class="key" viewBox="0 0 18 18" aria-hidden="true">' +
      '<path d="M4.5 12.5V8a4.5 4.5 0 0 1 9 0v4.5l1.3 1.5H3.2zM7.4 16.2h3.2"/></svg>' +
      '<div class="body"><span class="full"><span class="who"></span> <span class="what"></span></span>' +
      '<span class="who short">Notifications off in Settings</span></div>' +
      (off ? '' : '<button class="go" type="button"><span class="full"></span><span class="short"></span></button>') +
      '<button class="x" type="button" title="Not now" aria-label="Not now">\u00d7</button></div>';
    box.querySelector('.who').textContent = off ? 'Notifications are off'
      : failed ? 'Notifications did not turn on' : 'Get alerts from Sessions';
    box.querySelector('.what').textContent = off ? 'Settings \u203a Notifications \u203a Sessions' : '';
    box.querySelector('.x').onclick = () => {
      box.innerHTML = '';
      try { localStorage.setItem(LATER, String(Date.now())); } catch (_) {}
    };
    const go = box.querySelector('.go');
    if (!go) return;
    go.querySelector('.full').textContent = failed ? 'Try again' : 'Turn on';
    go.querySelector('.short').textContent = failed ? 'Try again' : 'Get alerts';
    go.onclick = async () => {
      go.disabled = true;
      go.textContent = 'Turning on\u2026';
      try {
        const p = await Notification.requestPermission();
        if (p !== 'granted') return ask(ready, false);
        await subscribe(ready);
        box.innerHTML = '';
      } catch (_) { ask(ready, true); }
    };
  }

  if (can) {
    const ready = navigator.serviceWorker.register('/sw.js');
    ready.catch(() => {});
    // Not part of the first screen, so it never holds up the list.
    if (Notification.permission === 'granted') Promise.resolve(window.osmosisStartDone).then(() => subscribe(ready)).catch(() => {});
    else if (!putAway()) ask(ready, false);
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
// A card keeps the height it had when Stop was pressed until the stop is done: its facts line
// changes ("Idle" and its time become "Stopping"), and on a wide screen the line then fits on one
// row where it took two, so the card (and its row of cards) shrank and the cards below jumped up.
function holdHeight(ids) {
  for (const id of ids) {
    const el = list.querySelector(':scope > .row[data-id="' + CSS.escape(id) + '"]:not(.compact)');
    if (el) el.style.minHeight = el.getBoundingClientRect().height + 'px';
  }
}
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
// A new order from the server waits the same time before it is drawn: a
// session that has just gone idle (or busy again a moment later) does not
// send its card jumping straight away. Each newer order starts the wait
// again, and the cards then move once, straight to the latest one.
// One second.
const HOLD_MS = 1000;
// After a touch the countdown bar first grows back to full over REFILL_MS,
// then runs out over HOLD_MS, so a touch holds the order a little longer.
const REFILL_MS = 320;
const TOUCH_MS = REFILL_MS + HOLD_MS;
let lastTouch = 0;
let drawnOrder = [];      // session ids, in the order last put on screen
let settleT = null;
let serverOrder = '';     // the server's order of the cards already on screen
let orderSince = 0;       // ...and when it last changed
let orderT = null;
function newOrder(sessions) {
  if (!drawnOrder.length) {   // the first list: nothing on screen to hold
    serverOrder = sessions.map(s => s.session_id).join();
    return;
  }
  const shown = new Set(drawnOrder);
  const order = sessions.map(s => s.session_id).filter(id => shown.has(id)).join();
  if (order === serverOrder) return;
  serverOrder = order;
  orderSince = performance.now();
  clearTimeout(orderT);
  orderT = setTimeout(() => render(lastSessions), HOLD_MS + 50);
}
// A mouse is left out: its pointer moving or clicking somewhere else on the
// page kept restarting the wait on a desktop, so a card never got to move.
// A card a mouse is about to click is still safe: a click just after the cards
// moved goes to the card it was aimed at (aimedAt).
function touched(e) {
  if (e && e.pointerType === 'mouse') return;
  lastTouch = performance.now();
  clearTimeout(settleT);
  settleT = setTimeout(() => render(lastSessions), TOUCH_MS + 50);
  if (!soonT) soonT = requestAnimationFrame(() => { soonT = 0; tickSoon(); });
}
for (const ev of ['pointerdown', 'pointermove', 'wheel', 'touchstart',
                  'keydown', 'scroll'])
  addEventListener(ev, touched, {passive: true, capture: true});

function holding() {
  return busy || pending.size > 0 || performance.now() - lastTouch < TOUCH_MS ||
    performance.now() - orderSince < HOLD_MS ||
    !!document.querySelector('dialog[open]');
}

// Keep every card that was already on screen where it was. A card that is new
// goes straight in above every card on screen that the server lists after it.
// So a session just started (which the server lists first) appears
// at the top at once, rather than at the bottom until the hold runs out.
// A card that is starting is not held either: it is the one card the user
// is watching, and holding it left a resumed session sitting in the Stopped
// list for seconds, then jumping to the top once it was already up.
function heldOrder(sessions) {
  if (!holding() || !drawnOrder.length) return sessions;
  const at = new Map(drawnOrder.map((id, i) => [id, i]));
  const key = new Array(sessions.length);
  let next = drawnOrder.length;
  for (let i = sessions.length - 1; i >= 0; i--) {
    const id = sessions[i].session_id;
    if (at.has(id) && !booting(sessions[i])) { key[i] = at.get(id); next = Math.min(next, key[i]); }
    else key[i] = next - 0.5 + i / (2 * sessions.length);
  }
  return sessions.map((s, i) => ({s, k: key[i]}))
    .sort((a, b) => a.k - b.k)
    .map(x => x.s);
}

// Which cards on screen the hold is keeping out of their place: the ones that
// will slide, change part or fold away when it ends. A card that changes part
// always counts; within the list, only the fewest cards that have to move
// count (the ones outside the longest run already in the right order), so one
// card leaving the top marks that card, not every card closing the gap.
function movers(raw, shown, shownGroup) {
  const out = new Set();
  if (!holding() || !drawnOrder.length) return out;
  const g = groups(raw, false);
  const truth = byGroup(raw, g).map(s => s.session_id);
  const pos = new Map(truth.map((id, i) => [id, i]));
  const was = new Set(drawnOrder);
  const ids = shown.map(s => s.session_id).filter(id => was.has(id) && pos.has(id));
  for (const id of ids) if (g.get(id) !== shownGroup.get(id)) out.add(id);
  const rest = ids.filter(id => !out.has(id)), p = rest.map(id => pos.get(id));
  const tails = [], prev = new Array(p.length);
  for (let i = 0; i < p.length; i++) {
    let lo = 0, hi = tails.length;
    while (lo < hi) { const m = (lo + hi) >> 1; if (p[tails[m]] < p[i]) lo = m + 1; else hi = m; }
    prev[i] = lo ? tails[lo - 1] : -1;
    tails[lo] = i;
  }
  const stay = new Set();
  for (let i = tails.length ? tails[tails.length - 1] : -1; i >= 0; i = prev[i]) stay.add(i);
  rest.forEach((id, i) => { if (!stay.has(i)) out.add(id); });
  return out;
}

// A card about to move has its outline lit, and the lit part runs out
// exactly when the hold ends and the card goes. It stays full and still while
// the hold is not counting down (a finger on the page, a request on its way, a
// dialog open), so it always tells the truth about when the card will move.
// With reduced motion it fades instead of shrinking.
let soonT = 0;
function paintSoon(ids) {
  for (const el of list.children) {
    if (!el.classList.contains('row') || el.classList.contains('leaving')) continue;
    let bar = el.querySelector(':scope>.soon');
    if (!ids.has(el.dataset.id)) { bar?.remove(); continue; }
    if (!bar) {
      bar = document.createElement('i');
      bar.className = 'soon';
      bar.setAttribute('aria-hidden', 'true');
      bar.innerHTML = '<svg><path pathLength="1"/></svg>';
      el.appendChild(bar);
      new ResizeObserver(() => shapeSoon(el, bar)).observe(bar);
    }
    shapeSoon(el, bar);
  }
  tickSoon();
}
// The outline as one line that starts at the tip of the top-left corner (the middle of
// its curve), goes round clockwise and comes back to that same tip.
function framePath(w, h, r) {
  r = Math.max(0, Math.min(r, w / 2, h / 2));
  const n = v => +v.toFixed(2), k = n(r * (1 - Math.SQRT1_2)), a = `A${n(r)} ${n(r)} 0 0 1`;
  return `M${k} ${k}${a} ${n(r)} 0H${n(w - r)}${a} ${n(w)} ${n(r)}V${n(h - r)}${a} ${n(w - r)} ${n(h)}`
    + `H${n(r)}${a} 0 ${n(h - r)}V${n(r)}${a} ${k} ${k}`;
}
function shapeSoon(el, bar) {   // follows the card's size and its corners (smaller on a one-line card)
  const r = parseFloat(getComputedStyle(el).borderTopLeftRadius) - 1;
  const d = framePath(bar.clientWidth - 2, bar.clientHeight - 2, r || 0);
  const path = bar.querySelector('path');
  if (path.getAttribute('d') !== d) path.setAttribute('d', d);
}
// When the wait starts again (a finger back on the page) the bar grows back
// to full over REFILL_MS instead of jumping there, then runs out over HOLD_MS;
// the card moves exactly when it runs out.
const REFILL_EASE = 'cubic-bezier(.2,.7,.3,1)';
function soonShown(el) {   // how much of the outline is lit right now, 0 to 1
  const cs = getComputedStyle(el);
  if (calm()) return (parseFloat(cs.opacity) - .2) / .8;
  const off = parseFloat(cs.strokeDashoffset);
  return isNaN(off) ? 1 : 1 - off;
}
function tickSoon() {
  const bars = list.querySelectorAll('.row>.soon');
  if (!bars.length) return;
  const still = busy || pending.size > 0 || !!document.querySelector('dialog[open]');
  // Time until the card moves; over HOLD_MS while a touch's refill is still under way.
  const left = still ? HOLD_MS
    : Math.max(0, Math.min(TOUCH_MS, Math.max(lastTouch + TOUCH_MS, orderSince + HOLD_MS) - performance.now()));
  const draw = v => calm() ? {opacity: .2 + .8 * v} : {strokeDashoffset: String(+(1 - v).toFixed(4))};
  for (const bar of bars) {
    const b = bar.querySelector('path');   // the outline is what runs out
    if (!b) continue;
    const live = b._run && bar.isConnected && b._run.playState !== 'idle';
    const shown = live ? soonShown(b) : 1;
    if (still || left > HOLD_MS) {   // filling back up to full
      b._run?.cancel();
      b._run = still
        ? b.animate([draw(shown), draw(1)], {duration: REFILL_MS, easing: REFILL_EASE, fill: 'forwards'})
        : b.animate([{...draw(shown), easing: REFILL_EASE},
                     {...draw(1), offset: (left - HOLD_MS) / left, easing: 'linear'},
                     draw(0)],
                    {duration: left, fill: 'both'});
      b._run.refill = true;
      continue;
    }
    if (!live || b._run.refill) {
      b._run?.cancel();
      b._run = b.animate([draw(1), draw(0)], {duration: HOLD_MS, easing: 'linear', fill: 'both'});
    }
    b._run.currentTime = HOLD_MS - left;
    b._run.play();
  }
}

// A tap that lands just after the cards moved was aimed at what was there before: a person
// needs about 300 ms to see a move and aim again. So a press looks up which card was at that
// spot then, and opens that one. Every tap used to be ignored for half a second after any
// card changed place, even on cards that had stayed put, so while a few stopped sessions left
// the list one by one, tapping another did nothing (user 2026-12-25).
const AIM_MS = 300;
let spots = [];               // {at, cards}: where every card was, up to that moment
let aim = null;               // the last press: the card it was meant for ('' for none), whether on a button
const movedAt = new Map();    // session id -> when its card last changed place
const holds = (r, x, y) => x >= r.left && x < r.right && y >= r.top && y < r.bottom;
function cardSpots() {
  const cards = new Map();
  for (const el of list.children)
    if (el.classList.contains('row') && !el.classList.contains('leaving'))
      cards.set(el.dataset.id, {box: el.getBoundingClientRect(),
        buttons: [...el.querySelectorAll('button')].map(b => b.getBoundingClientRect())});
  return cards;
}
function keepSpots(cards) {
  const at = performance.now();
  spots = spots.filter(s => s.at > at - AIM_MS).concat({at, cards});
}
function aimedAt(x, y, t) {   // null: nothing moved lately, so it is what is under the finger
  const s = spots.find(s => s.at > t - AIM_MS);
  if (!s) return null;
  for (const [id, c] of s.cards)
    if (holds(c.box, x, y)) return {id, button: c.buttons.some(b => holds(b, x, y))};
  return {id: '', button: false};
}
addEventListener('pointerdown', e => {
  const t = performance.now(), on = e.target.closest?.('#list>.row');
  aim = aimedAt(e.clientX, e.clientY, t) ||
        {id: on ? on.dataset.id : '', button: !!e.target.closest?.('button')};
  Object.assign(aim, {x: e.clientX, y: e.clientY, t});
}, {passive: true, capture: true});
addEventListener('keydown', () => { aim = null; }, {passive: true, capture: true});
// A click with no press of its own (a screen reader's) is never judged by an old press.
const misaimed = id => !!aim && performance.now() - aim.t < 1500 && aim.id !== id;
const meantLink = () => aim.button ? null : [...list.children].find(el =>
  el.dataset.id === aim.id && !el.classList.contains('leaving'))?.querySelector(':scope>a.open');
// Stop and Resume do something, so they never follow the finger to another card: on a card
// that itself moved within the last half second, or was not the one aimed at, they do nothing.
const slipped = id => misaimed(id) || performance.now() - (movedAt.get(id) ?? -1e9) < 500;
// The tap can also end where there is no link to open: on a stopped row that slid in there, or on
// the list itself when the card left between a mouse button's down and up. A drag is not a tap.
list.addEventListener('click', e => {
  if (e.target.closest('a.open') || !misaimed(e.target.closest('.row')?.dataset.id)) return;
  if (Math.hypot(e.clientX - aim.x, e.clientY - aim.y) < 10) meantLink()?.click();
});

// Which part of the page a card is in: running sessions at the top, the
// headless helpers the hooks start in a list of their own under them (they come
// and go by themselves and are not sessions you talk to), then the stopped ones. While the order is held, a card stays in the
// part it was drawn in, so it never changes shape under a finger either.
let drawnGroup = new Map();
let toTop = false;          // set by a Resume press: the next draw takes the page to the top
let drawnCtx = new Map();   // session id -> the context reading last drawn, for the count-up
const running = s => s.live || s.starting;
// From the Resume press until the session can be opened (its bridge is up),
// the card looks one way: orange, "Starting", no Stop. It used to turn green
// with a Stop button the moment the process appeared, while its label still
// said Starting for a few seconds more.
const booting = s => s.starting || justUp(s);
function groups(sessions, hold = holding()) {
  const g = new Map();
  for (const s of sessions) {
    const id = s.session_id;
    g.set(id, booting(s) ? 'run'
      : hold && drawnGroup.has(id) ? drawnGroup.get(id)
      : running(s) ? (s.helper ? 'help' : 'run') : isOld(s) ? 'old' : 'stop');
  }
  return g;
}
// Stopped sessions last used over a week ago fold under "Older": a year of
// history kept in one column buried the ones in use this week.
const OLD_AFTER = 7 * 86400;
const isOld = s => !!s.mtime && Date.now() / 1000 - s.mtime > OLD_AFTER && !s.error && !s.compacting;
let showOld = false;
const byGroup = (list, g) =>
  ['run', 'help', 'stop', 'old'].flatMap(k => list.filter(s => (g.get(s.session_id) || 'stop') === k));
const HEADS = {
  run: ['Running', ''],
  help: ['Helpers', 'Headless claude -p runs started by hooks, not sessions. ' +
                    'They exit on their own; stopping one only aborts its task.'],
  stop: ['Stopped', ''],
  old: ['Older', ''],
};
const CHEVRON = '<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M3 4.5l3 3 3-3" fill="none" ' +
  'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';

// A kept row's button was made by an earlier draw; it acts on the session as the
// latest poll knows it (busy or idle decides whether Stop asks first).
const current = s => lastSessions.find(x => x.session_id === s.session_id) || s;
const swapped = new Set();   // rows drawn this time as a new element in a new shape

function render(sessions) {
  sessions = withPromoted(sessions);
  openIfUp(sessions);
  newOrder(sessions);
  const raw = sessions;
  sessions = heldOrder(sessions);
  const group = groups(sessions);
  sessions = byGroup(sessions, group);
  const soon = movers(raw, sessions, group);
  drawnGroup = group;
  const order = sessions.map(s => s.session_id);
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
    sessions = byGroup(scored.map(x => { hits.set(x.s.session_id, x.m.ranges); return x.s; }), group);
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
  // The cards themselves are kept too: one that is not in the new list fades
  // out where it stood while the others close the gap, instead of vanishing.
  const before = new Map(), olds = new Map();
  for (const el of list.children) {
    if (!el.dataset.id || el.classList.contains('leaving')) continue;
    before.set(el.dataset.id, el.getBoundingClientRect());
    olds.set(el.dataset.id, el);
  }
  const were = cardSpots();
  const box = list.getBoundingClientRect();
  const counts = [];

  // Each poll builds the rows afresh off screen, but only rows that changed
  // reach the page: an unchanged row keeps its very element, and a changed one
  // keeps its element and takes the new insides. Clearing the list and drawing
  // it again on every poll (each 5 s, each second while one starts) swapped the
  // button under a finger mid-tap, so the tap did nothing, and dropped the
  // keyboard focus.
  const next = [];
  swapped.clear();
  const keep = (fresh) => {
    const id = fresh.dataset.id, old = olds.get(id);
    const sig = fresh.className + '|' + fresh.title + '|' + fresh.innerHTML;
    // A row that changes shape (a stopped row resumed into a card, a card
    // stopped into a row) is a new element: the old one fades where it stood
    // and the new one grows in at its place, instead of one shape jumping
    // into the other mid-slide.
    const reshaped = old && old.classList.contains('compact') !== fresh.classList.contains('compact');
    if (reshaped) swapped.add(id);
    if (!old || old.tagName !== fresh.tagName || reshaped) { fresh.dataset.sig = sig; next.push(fresh); return fresh; }
    if (old.dataset.sig !== sig) {
      old.className = fresh.className;
      old.title = fresh.title;
      morph(old, fresh);
      old.dataset.sig = sig;
    }
    next.push(old);
    return old;
  };
  let headed = '';
  const nRun = sessions.filter(s => (group.get(s.session_id) || 'stop') === 'run').length;
  const nOld = sessions.filter(s => group.get(s.session_id) === 'old').length;
  // Stop all once there are two to stop, and not over a search's results. Only what a
  // press would really stop counts: a card still starting, one already stopping (kept in
  // Running while the order holds) or a helper is nothing to stop.
  const nStop = sessions.filter(s => s.live && !s.helper && !booting(s) && !stopping.has(s.session_id)).length;
  stopTile.classList.toggle('off', !(nStop > 1 && !words.length));
  // While searching every match shows, folded or not.
  const folded = !showOld && !words.length;
  for (const s of sessions) {
    const part = group.get(s.session_id) || 'stop';
    const compact = part !== 'run';
    if (part !== headed && part === 'old') {
      headed = part;
      // The fold is one 44pt button the width of the list: its name, how many
      // it holds, and a chevron that turns when it is open.
      const h = document.createElement('div');
      h.className = 'group-head fold' + (folded ? '' : ' open');
      h.dataset.id = '~old';
      const t = document.createElement('h2');
      const b = document.createElement('button');
      b.type = 'button';
      b.setAttribute('aria-expanded', String(!folded));
      b.innerHTML = '<span>Older</span><span class="n">' + nOld + '</span>' + CHEVRON;
      if (!words.length) b.onclick = () => { showOld = !showOld; render(lastSessions); };
      else b.disabled = true;
      t.appendChild(b);
      h.appendChild(t);
      keep(h);
    }
    if (part === 'old' && folded) continue;
    if (part !== headed) {
      headed = part;
      // Running has its count; Stop all is the tile in the bottom-left corner.
      const h = document.createElement('div');
      h.className = 'group-head';
      h.dataset.id = '~' + part;
      const t = document.createElement('h2');
      t.textContent = HEADS[part][0];
      if (part === 'run') {
        const n = document.createElement('span');
        n.className = 'n';
        n.textContent = nRun;
        t.append(' ', n);
      }
      if (HEADS[part][1]) h.title = HEADS[part][1];
      h.appendChild(t);
      keep(h);
    }
    const row = document.createElement('div');
    row.dataset.id = s.session_id;
    const boot = booting(s);
    row.className = 'row' + (boot ? ' starting' : s.live ? ' on' : '') +
                    (s.error && !s.live && !s.starting ? ' bad' : '') +
                    (compact ? ' compact' : '') + (goCard(s, boot) ? ' go' : '');
    // RSS only for live rows, and only in MB: when the container is full the
    // question is always "which of these do I stop", and that is the number
    // that answers it. The context reading is not repeated here — it is the
    // card's hero number.
    const mem = s.live && s.rss_mb
      ? '<span class="mem" title="Memory in use">' + s.rss_mb + ' MB</span>' : '';
    let pill = statePill(s, !!openWhenUp && openWhenUp.id === s.session_id);
    if (goCard(s, boot)) pill = pill.replace(/<\/span>$/, TO_ARROW + '</span>');
    const facts = pill + (s.error
      ? '<span class="err" title="' + esc(s.error).replace(/"/g, '&quot;') + '">' + esc(s.error) + '</span>'
      // A session waiting out the limit says when it resumes; when it last
      // wrote is beside the point then, and both do not fit on a phone.
      : whenChip(s));
    const dot = boot ? ' starting' : s.live ? (s.status === 'busy' ? ' busy' : ' on') : '';
    // A running card is one line of what it is doing, then one line of what it runs
    // on: the model, how often it compacted, and how full its context is. Where
    // the card is wide the model, the compactions and the memory join the first
    // line as one run from the left, and the bar has the second to itself: the
    // model and the compactions are written in both places and the styles show one.
    row.innerHTML = compact
      ? '<span class="dot' + dot + '"></span>' +
        '<div class="meta"><div class="title"></div><div class="badges">' + modelChip(s) +
        compactChip(s) + '</div>' +
        ctxHero(s.ctx, ctxMax(s), s.ctx_after) + mem + ctxGauge(s.ctx, ctxMax(s), false, s.ctx_after) +
        '<div class="facts">' + facts + '</div></div>'
      : '<span class="dot' + dot + '"></span>' +
        '<div class="meta"><div class="title"></div>' +
        '<div class="facts">' + facts + modelChip(s) + compactChip(s) + mem + '</div>' +
        '<div class="fuel">' + modelChip(s) + compactChip(s) + ctxGauge(s.ctx, ctxMax(s), true, s.ctx_after) + '</div>' +
        ctxHero(s.ctx, ctxMax(s), s.ctx_after) + '</div>';
    paintTitle(row.querySelector('.title'), s.title, hits.get(s.session_id));
    const was = drawnCtx.get(s.session_id);
    const counted = before.has(s.session_id) && was > 0 && s.ctx > 0 && was !== s.ctx;

    const btn = document.createElement('button');
    // Waiting on a full card: a sign, with the word for screen readers.
    // Starting fills a play sign; stopping fades a stop square.
    const wait = (word, sign) => {
      if (compact) { btn.textContent = word + '…'; return; }
      btn.innerHTML = '<span class="' + sign + '"></span>';
      btn.setAttribute('aria-label', word);
    };
    if (boot) {
      wait('Starting', 'rise');
      btn.className = 'boot';
      btn.disabled = true;
    } else if (s.live && stopping.has(s.session_id)) {
      wait('Stopping', 'halt');
      btn.className = 'stop';
      btn.disabled = true;
    } else if (s.compacting) {
      // Being made smaller in the background; it can be resumed once that is done.
      btn.textContent = 'Compacting…';
      btn.disabled = true;
      btn.title = 'Being compacted in the background. Resume comes back in a few minutes.';
    } else if (s.live) {
      btn.textContent = 'Stop';
      btn.className = 'stop';
      btn.onclick = () => { if (!slipped(s.session_id)) act('stop', current(s)); };
    } else {
      btn.textContent = 'Resume';
      btn.className = 'go';
      btn.onclick = () => { if (!slipped(s.session_id)) act('resume', current(s)); };
    }
    row.appendChild(btn);
    // A running card is a link to the session's own page in the Claude app, and
    // so is a resumed one while it starts: its page is the one it had before, so
    // a tap opens it in the app at once and it comes alive there when it is up.
    // A tap on Stop does not open it, and one landing while the cards are still
    // sliding opens the card it was aimed at (openTap).
    const link = boot ? (s.helper ? '' : linkOf(s)) : s.live ? linkOf(s) : '';
    if (link) {
      const open = document.createElement('a');
      open.className = 'open';
      open.href = link;
      open.target = '_blank';
      open.rel = 'noopener';
      open.setAttribute('aria-label', 'Open ' + s.title + ' in the Claude app');
      row.appendChild(open);
      row.title = boot ? 'Open in the Claude app; it connects once started' : 'Open in the Claude app';
      open.addEventListener('click', openTap);
    } else if (boot && !s.helper) {
      const want = document.createElement('span');
      const on = !!openWhenUp && openWhenUp.id === s.session_id;
      want.className = 'open';
      want.setAttribute('role', 'button');
      want.tabIndex = 0;
      want.setAttribute('aria-pressed', String(on));
      want.setAttribute('aria-label', 'Open ' + s.title + ' in the Claude app once it has started');
      want.onclick = wantOpenTap;
      want.onkeydown = wantOpenKey;
      row.appendChild(want);
      row.title = on ? 'Opens in the Claude app once started. Tap again to cancel.'
        : 'Tap to open it in the Claude app once started';
    }
    // The count-up runs on the card on screen, which keeps its own figure and gauge.
    const shown = keep(row);
    if (counted) counts.push([shown, was, s.ctx, ctxMax(s)]);
  }
  // A search that names no session offers to start one under that name: the
  // name is already typed, so it is one tap instead of New, typing it again
  // and Start. Only for a name the server would take.
  const typed = document.getElementById('q').value.trim();
  const offer = words.length && TITLE_OK.test(typed) &&
    !lastSessions.some(s => (s.title || '').toLowerCase() === typed.toLowerCase());
  if (offer) {
    const row = document.createElement('div');
    row.className = 'row compact startnew';
    row.dataset.id = '~new';
    row.innerHTML = '<span class="dot plus" aria-hidden="true"></span><div class="meta"><div class="title"></div>' +
      '<div class="facts"><span class="when">New session</span></div></div>';
    row.querySelector('.title').textContent = typed;
    const btn = document.createElement('button');
    btn.className = 'go';
    btn.textContent = 'Start';
    btn.setAttribute('aria-label', 'Start a new session called ' + typed);
    btn.onclick = () => startFromSearch(typed);
    row.appendChild(btn);
    keep(row);
  }
  empty.hidden = sessions.length > 0 || !!offer;
  // Put the rows in their order, moving only those out of place, and take away
  // what is no longer listed (the first draw's placeholders, a session that went);
  // enterLeave() below fades a departed card out where it stood.
  const wanted = new Set(next);
  for (const el of [...list.children])
    if (!wanted.has(el) && !el.classList.contains('leaving')) el.remove();
  let at = list.firstElementChild;
  for (const el of next) {
    while (at && at.classList.contains('leaving')) at = at.nextElementSibling;
    if (el === at) { at = at.nextElementSibling; continue; }
    list.insertBefore(el, at);
  }
  // A stop that is done (or refused) lets its card take its own height again.
  for (const el of next) if (el.style.minHeight && !stopping.has(el.dataset.id)) el.style.minHeight = '';
  drawnCtx = new Map(sessions.map(s => [s.session_id, s.ctx]));
  // Resume moves the card to the top of the list. When that is above the
  // screen (pressed far down the Stopped list), the page goes to the top with
  // it, before the slide below is worked out: every card then slides from
  // where it was on screen to where it is now, and the resumed card stays in
  // sight the whole way instead of flying off the top.
  if (toTop) {
    toTop = false;
    const pg = document.getElementById('page');
    if (pg.scrollTop > 0 && list.getBoundingClientRect().top < pg.getBoundingClientRect().top)
      pg.scrollTop = 0;
  }
  countUp(counts);
  enterLeave(before, olds, box);
  slideFrom(before, were);
  paintSoon(soon);
}

// A changed row takes the new insides into the elements it already has: a
// text that changed is rewritten, a part that is new is added and one that
// went is taken away, and everything else stays the very same element. Moving
// the freshly built insides in instead put a new title, new chips and a new
// gauge on screen at every change (a running card's memory changes on every
// poll), so the gauge's width could not slide and anything watching the page
// saw each part vanish and reappear.
function morph(old, fresh) {
  let at = old.firstChild;
  for (const f of [...fresh.childNodes]) {
    if (at && at.nodeType === f.nodeType && (f.nodeType !== 1 || at.tagName === f.tagName)) {
      if (f.nodeType === 1) {
        for (const a of [...at.attributes]) if (!f.hasAttribute(a.name)) at.removeAttribute(a.name);
        for (const a of [...f.attributes]) if (at.getAttribute(a.name) !== a.value) at.setAttribute(a.name, a.value);
        if (at.onclick !== f.onclick) at.onclick = f.onclick;   // a button acts as the new draw says
        morph(at, f);
      } else if (at.nodeValue !== f.nodeValue) at.nodeValue = f.nodeValue;
      at = at.nextSibling;
    } else old.insertBefore(f, at);
  }
  while (at) { const n = at.nextSibling; old.removeChild(at); at = n; }
}

// A context reading that changed counts up (or down) to its new figure, and
// its gauge grows from where it was, rather than both jumping.
function countUp(counts) {
  if (!counts.length || calm()) return;
  const pct = (n, max) => Math.min(100, n / (max / 100)).toFixed(1) + '%';
  const bars = counts.map(([row, from, , max]) => {
    const i = row.querySelector('.gauge i');
    if (i) i.style.width = pct(from, max);
    return i;
  });
  void list.offsetWidth;   // the old width is drawn first, so the change below transitions
  counts.forEach(([row, from, to, max], k) => {
    if (bars[k]) bars[k].style.width = pct(to, max);
    const text = row.querySelector('.ctxbig')?.firstChild;
    const a = Math.round(from / 1000), b = Math.round(to / 1000);
    if (!text || text.nodeType !== 3 || a === b) return;
    const t0 = performance.now();
    const step = now => {
      // A frame's time can be a little before t0 (it is when the frame began): never count below the start.
      const t = Math.max(0, Math.min(1, (now - t0) / 450)), e = 1 - Math.pow(1 - t, 3);
      if (!text.isConnected) return;
      text.nodeValue = Math.round(a + (b - a) * e) + 'k';
      if (t < 1) requestAnimationFrame(step);
    };
    text.nodeValue = a + 'k';
    requestAnimationFrame(step);
  });
}

// A card that is new on this draw fades in where it lands; one that is gone
// fades out where it was, held there out of the grid's flow, so the cards
// around it can slide over (slideFrom) without anything blinking out. The
// first draw over the placeholder shapes does neither.
function enterLeave(before, olds, box) {
  if (!before.size) return;
  const still = calm();
  for (const el of list.children) {
    if (before.has(el.dataset.id) && !swapped.has(el.dataset.id)) continue;
    paintMove(el, still ? [{show: 0}, {show: 1}] : [{show: 0, size: .97}, {show: 1, size: 1}],
              {duration: 260, easing: 'cubic-bezier(.2,.8,.2,1)'});
  }
  for (const [id, el] of olds) {
    if (el.parentNode === list) continue;
    const r = before.get(id);
    el.classList.add('leaving');
    Object.assign(el.style, {position: 'absolute', margin: '0', pointerEvents: 'none',
      left: (r.left - box.left) + 'px', top: (r.top - box.top) + 'px',
      width: r.width + 'px', height: r.height + 'px'});
    list.appendChild(el);
    paintMove(el, [{show: 1}, {show: 0}], {duration: 200, easing: 'ease-in', fill: 'forwards'})
      .onfinish = () => el.remove();
  }
}

// The pill naming what a live (or starting) session is doing. Claude has a few
// words for "waiting on you"; they all get the one amber pill.
const STATES = {
  busy:            ['busy',  'Busy',    'Working on a reply'],
  idle:            ['idle',  'Idle',    'Waiting for your next message'],
  shell:           ['shell', 'Shell',   ''],
  waiting:         ['wait',  'Waiting', 'Needs your answer or permission'],
  needs_input:     ['wait',  'Waiting', 'Needs your answer or permission'],
  requires_action: ['wait',  'Waiting', 'Needs your answer or permission'],
  blocked:         ['wait',  'Waiting', 'Needs your answer or permission'],
};
const EFFORTS = ['low', 'medium', 'high', 'xhigh', 'max'];

// "claude-opus-5-5" reads as "Opus 5.5", "claude-haiku-4-5-20251001" as
// "Haiku 4.5"; an id of any other shape is shown as it is.
function modelName(id) {
  const m = /^claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?$/.exec(id);
  if (!m) return id;
  return m[1].charAt(0).toUpperCase() + m[1].slice(1) + ' ' + m[2] + (m[3] ? '.' + m[3] : '');
}

// Only on running cards: a stopped session comes back on whatever /session
// starts it with, so what it last ran on would only mislead.
function modelChip(s) {
  if (!s.live || !s.model || s.model === '<synthetic>') return '';
  const name = modelName(s.model);
  const level = EFFORTS.indexOf(s.effort) + 1;
  let dial = '';
  if (level) {
    // A half circle from the left (low) to the right (max); the lit arc and
    // the needle stop at the effort's place on it.
    const t = Math.PI * (1 - (level - 1) / 4);
    const at = r => (7 + r * Math.cos(t)).toFixed(2) + ' ' + (8 - r * Math.sin(t)).toFixed(2);
    dial = '<svg viewBox="0 0 14 9.5" aria-hidden="true"' +
           (level === 5 ? ' class="max"' : level === 4 ? ' class="hot"' : '') + '>' +
           '<path class="track" d="M1.5 8A5.5 5.5 0 0 1 12.5 8"/>' +
           (level > 1 ? '<path d="M1.5 8A5.5 5.5 0 0 1 ' + at(5.5) + '"/>' : '') +
           '<path d="M7 8L' + at(4.3) + '" stroke-width="1.3"/><circle cx="7" cy="8" r="1.3"/></svg>';
  }
  const hint = name + (level ? ' at ' + s.effort + ' effort' : '');
  return '<span class="model" title="' + esc(hint) + '">' + dial + '<span class="nm">' + esc(name) + '</span></span>';
}

// A session that just came up is in the registry ~2 s before its bridge to the
// Claude app is; tapping it then opens nothing. So it reads "Starting" until the
// bridge is there, for its first minute (a session without one stays usable).
// A helper never connects to the Claude app, so it is never "starting": counting it
// as one put every new helper among the running sessions for its first minute.
// Tapping a starting card asks for that session to open in the Claude app the moment
// it can (its bridge is up), instead of waiting on the card and tapping again.
// A resumed session's card is a plain link instead (its page is known,
// linkOf): on a phone only a tap reaches the Claude app, and a card that lit up for a
// second tap just pulsed at the user. So this wish is for a session
// with no page yet, one just started from New. One card at a time, as several opening by themselves would be a mess:
// tapping another card moves the wish there, tapping the same card again drops it. A
// start that fails or is stopped drops it too, and so do 5 minutes without it coming up.
let openWhenUp = null;   // {id, at}
// On a phone the wish ends in the card lighting up for a tap instead (see openIfUp).
let readyToOpen = null;  // {id, at}
const TO_ARROW = '<svg class="to" viewBox="0 0 8 8" aria-hidden="true"><path d="M1.5 6.5l5-5M2.5 1.5h4v4"/></svg>';
// The address of a session's page in the Claude app, or '' when it has none yet
// (a brand-new session gets one only once it is up). The id is checked for its
// shape because it goes into a link.
function linkOf(s) {
  const id = (s.live && s.bridge_id) || s.link_id || '';
  return /^session_[A-Za-z0-9]+$/.test(id) ? 'https://claude.ai/code/' + id : '';
}
// A tap on a card's link: it has been opened, so nothing is left to open or light
// up for it. A tap that landed on this card because the cards had just moved opens
// the one it was aimed at: the link takes that address for this one tap, since on a
// phone only the link under the finger reaches the Claude app.
function openTap(e) {
  const link = e.currentTarget;
  let row = link.closest('.row');
  if (misaimed(row.dataset.id)) {
    const meant = meantLink();
    if (!meant) { e.preventDefault(); return; }
    const own = link.href;
    link.href = meant.href;
    setTimeout(() => { if (link.href === meant.href) link.href = own; });
    row = meant.closest('.row');
  }
  const id = row.dataset.id;
  if (openWhenUp && openWhenUp.id === id) openWhenUp = null;
  if (readyToOpen && readyToOpen.id === id) { readyToOpen = null; row.classList.remove('go'); }
}
function goCard(s, boot) {
  return !!readyToOpen && readyToOpen.id === s.session_id && s.live && !boot;
}
function wantOpenTap(e) {
  const id = e.currentTarget.closest('.row').dataset.id;
  if (misaimed(id)) return;
  openWhenUp = openWhenUp && openWhenUp.id === id ? null : {id, at: Date.now()};
  render(lastSessions);
}
function wantOpenKey(e) {
  if (e.key !== 'Enter' && e.key !== ' ') return;
  e.preventDefault();
  wantOpenTap(e);
}
function openIfUp(sessions) {
  // The lit card goes dark after two minutes, or once the session is gone.
  if (readyToOpen && (Date.now() - readyToOpen.at > 120000 ||
      !sessions.some(x => x.session_id === readyToOpen.id && x.live))) readyToOpen = null;
  if (!openWhenUp) return;
  const s = sessions.find(x => x.session_id === openWhenUp.id);
  if (!s || (!s.live && !s.starting) || Date.now() - openWhenUp.at > 300000) { openWhenUp = null; return; }
  if (booting(s) || !s.live || !/^session_[A-Za-z0-9]+$/.test(s.bridge_id || '')) return;
  openWhenUp = null;
  // On a phone or tablet, iOS gives a claude.ai address to the Claude app only
  // when a finger taps the link: opened from here it showed claude.ai's sign-in
  // page in the in-app browser. So the card lights up for that
  // tap instead, and is brought into view.
  if (matchMedia('(pointer: coarse)').matches) {
    readyToOpen = {id: s.session_id, at: Date.now()};
    requestAnimationFrame(() => document.querySelector('.row.go')?.scrollIntoView({block: 'nearest', behavior: 'smooth'}));
    return;
  }
  const url = 'https://claude.ai/code/' + s.bridge_id;
  // A new tab where the browser allows one without a tap (as the card's own link
  // does); where it does not, this page goes there itself.
  const w = window.open(url, '_blank');
  if (w) { try { w.opener = null; } catch (_) {} } else location.assign(url);
}

function justUp(s) {
  return s.live && !s.helper && !s.bridged && s.started && Date.now() - s.started < 60000;
}

function statePill(s, marked) {
  if (booting(s)) return '<span class="state starting">Starting' + (marked ? TO_ARROW : '') + '</span>';
  if (s.live && stopping.has(s.session_id)) return '<span class="state stopping">Stopping</span>';
  if (s.limit_until) {
    // Hit the usage limit; the server continues it by itself at this time.
    const at = new Date(s.limit_until * 1000);
    const hm = at.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit', hour12: false});
    const when = at - Date.now() > 20 * 3600e3
      ? at.toLocaleDateString([], {weekday: 'short'}) + ' ' + hm : hm;
    return '<span class="state limit" title="Usage limit reached. It continues by itself then.">Resumes ' +
           esc(when) + '</span>';
  }
  if (!s.live || !s.status) return '';
  // Idle only between turns: it said it is waiting on something, so it is not done.
  if (s.status === 'idle' && s.waiting)
    return '<span class="state hold" title="Mid-task, waiting for something other than you">On hold</span>';
  const [cls, label, hint] = STATES[s.status] ||
    ['', s.status.charAt(0).toUpperCase() + s.status.slice(1).replace(/_/g, ' '), ''];
  return '<span class="state ' + cls + '"' + (hint ? ' title="' + hint + '"' : '') +
         '>' + esc(label) + '</span>';
}

let slideEnds = 0, watching = false;
function slideFrom(before, were) {
  if (!before.size) return;
  const still = calm(), at = performance.now();
  let moved = false;
  for (const el of list.children) {
    if (el.classList.contains('leaving')) continue;
    if (swapped.has(el.dataset.id)) { movedAt.set(el.dataset.id, at); moved = true; continue; }
    const was = before.get(el.dataset.id);
    if (!was) continue;
    const now = el.getBoundingClientRect();
    const dx = was.left - now.left, dy = was.top - now.top;
    if (Math.abs(dx) < 1 && Math.abs(dy) < 1) continue;
    movedAt.set(el.dataset.id, at);
    moved = true;
    if (still) continue;
    paintMove(el, [{x: dx, y: dy}, {x: 0, y: 0}],
              {duration: 320, easing: 'cubic-bezier(.2,.8,.2,1)'});
  }
  if (!moved) return;
  keepSpots(were);
  if (still) return;
  // A finger can be aimed at a card that is still sliding, so where they are is kept on the way.
  slideEnds = at + 320;
  if (watching) return;
  watching = true;
  const look = () => {
    keepSpots(cardSpots());
    if (performance.now() < slideEnds) setTimeout(look, 40); else watching = false;
  };
  setTimeout(look, 40);
}

// Opens a dialog with the list behind it held in place. A modal <dialog>
// still lets a swipe scroll the list underneath; the window itself never
// scrolls, so stopping the list is enough, and closing lets it move again.
// Only an iPhone needs it: elsewhere a dialog keeps swipes and the wheel to
// itself, and stopping the list redrew it all as the dialog came and went.
function openModal(dlg) {
  const page = document.getElementById('page');
  if (SMOOTH) page.style.overflowY = 'hidden';
  const unfit = fitAboveKeyboard(dlg);
  // On a phone, closing hands focus back to the button that opened the dialog,
  // which then shows as lit until the next tap somewhere else.
  // Its buttons close it through closeModal, so it can sink away first.
  const form = dlg.querySelector('form[method=dialog]');
  const submit = e => { e.preventDefault(); closeModal(dlg, e.submitter ? e.submitter.value : ''); };
  form?.addEventListener('submit', submit);
  dlg.addEventListener('close', () => {
    form?.removeEventListener('submit', submit);
    dlg.classList.remove('closing');
    page.style.overflowY = '';
    unfit();
    if (matchMedia('(hover:none)').matches) document.activeElement?.blur();
  }, {once: true});
  dlg.showModal();
}

// Plays the dialog's way out, then closes it with that answer. A second press
// while it is going changes nothing.
function closeModal(dlg, value) {
  if (!dlg.open || dlg.classList.contains('closing')) return;
  dlg.classList.add('closing');
  // Closed when its way out has played, not after a fixed 180 ms: that cut the end off
  // whenever the first frame came late. The timer is for an animation that never ends.
  let gone = false;
  const close = () => { if (!gone) { gone = true; dlg.close(value); } };
  Promise.all(dlg.getAnimations().map(a => a.finished)).then(close, close);
  setTimeout(close, 600);
}

// A phone keyboard covers the bottom of the screen without shrinking the
// page, and iOS ignores the viewport settings that would make it shrink, so
// a dialog centred on the page ends up with its buttons under the keyboard.
// While the keyboard is up, rest the dialog just above it; otherwise leave it
// centred where the stylesheet puts it.
function fitAboveKeyboard(dlg) {
  const vv = window.visualViewport;
  if (!vv) return () => {};
  const place = () => {
    if (vv.height > innerHeight - 100) {
      Object.assign(dlg.style, {margin: '', top: '', bottom: ''});
      return;
    }
    const top = vv.offsetTop + Math.max(12, vv.height - dlg.offsetHeight - 12);
    Object.assign(dlg.style, {margin: '0 auto', top: top + 'px', bottom: 'auto'});
  };
  vv.addEventListener('resize', place);
  vv.addEventListener('scroll', place);
  requestAnimationFrame(place);
  return () => {
    vv.removeEventListener('resize', place);
    vv.removeEventListener('scroll', place);
    Object.assign(dlg.style, {margin: '', top: '', bottom: ''});
  };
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
  openModal(dlg);
  return new Promise(res => {
    dlg.addEventListener('close', () => res(dlg.returnValue === 'ok'), {once: true});
  });
}

// The server's rule for a name (TITLE_RE): letters, digits, spaces and . + # / & ( ) - _
const TITLE_OK = /^[\p{L}\p{N}_ .+#\/&()-]{1,60}$/u;

async function startNew(name) {
  busy = true;
  const j = await post('/api/new', {title: name});
  toast(j.message || 'Starting…', !j.ok);
  busy = false;
  refresh();
  return j;
}

// What would stop a name from starting, said in the dialog while it is still
// open, so the typed name is not lost to a toast after it closes.
function newProblem(name) {
  if (!name) return 'Give it a name first.';
  if (!TITLE_OK.test(name)) return 'Use letters, digits, spaces and . + # / & ( ) - only, up to 60.';
  if (lastSessions.some(s => s.title === name)) return '“' + name + '” is already taken. Pick another name.';
  return '';
}
function showNewProblem(msg) {
  const input = document.getElementById('newtitle'), err = document.getElementById('newerr');
  err.textContent = msg;
  err.hidden = !msg;
  if (msg) input.setAttribute('aria-invalid', 'true'); else input.removeAttribute('aria-invalid');
  // The line makes the dialog taller: rest it above the keyboard again.
  window.visualViewport?.dispatchEvent(new Event('resize'));
}
// A name the server turned down comes back the next time the dialog opens.
let newDraft = '';

// Start from the search's offer: the search empties and the keyboard goes, so
// the new card is in sight at the top as it starts.
function startFromSearch(name) {
  if (busy) return;
  const q = document.getElementById('q');
  q.value = '';
  q.blur();
  render(lastSessions);
  startNew(name);
}

async function askNew() {
  const dlg = document.getElementById('newdlg');
  const input = document.getElementById('newtitle');
  input.value = newDraft;
  showNewProblem('');
  openModal(dlg);
  input.focus({preventScroll: true});
  const ok = await new Promise(res => {
    dlg.addEventListener('close', () => res(dlg.returnValue === 'ok'), {once: true});
  });
  if (!ok) return;
  const name = input.value.trim();
  if (newProblem(name)) return;
  newDraft = '';
  const j = await startNew(name);
  if (!j.ok) newDraft = name;
}
document.getElementById('new').onclick = askNew;
// Start with a name that cannot start keeps the dialog open and says why.
function tryStart(e) {
  const msg = newProblem(document.getElementById('newtitle').value.trim());
  showNewProblem(msg);
  if (msg) { e.preventDefault(); document.getElementById('newtitle').focus({preventScroll: true}); return; }
  closeModal(document.getElementById('newdlg'), 'ok');
}
document.getElementById('newok').onclick = tryStart;
document.getElementById('newtitle').oninput = () => showNewProblem('');
// Enter in the name field means Start. Left to the form, it presses the first
// button in it — Cancel — so typing a name and hitting Enter threw it away.
document.getElementById('newtitle').onkeydown = e => {
  if (e.key !== 'Enter' || e.isComposing) return;
  e.preventDefault();
  tryStart(e);
};

async function stopAll() {
  if (busy) return;
  // Helpers are not counted in Running and end on their own; the server skips them too.
  const live = lastSessions.filter(s => s.live && !s.helper);
  if (!live.length) return;
  const names = live.map(s => '<strong>' + esc(s.title) + '</strong>').join(', ');
  const okd = await confirmDialog(
    'Stop all ' + live.length + ' session' + (live.length === 1 ? '' : 's') + '?',
    'Stops ' + names + '. Their history is kept, so each can be resumed later '
      + '— but anything they are doing right now stops.',
    'Stop all', true);
  if (!okd) return;
  // Every card says what the press did straight away, as a single Stop does.
  holdHeight(live.map(s => s.session_id));
  live.forEach(s => stopping.add(s.session_id));
  clearTimeout(window._stopAllT);
  window._stopAllT = setTimeout(() => { stopping.clear(); refresh(); }, 120000);
  render(lastSessions);
  busy = true;
  const j = await post('/api/stop-all');
  // Refused: every card goes back to what it was straight away, not at the next poll that
  // gets through (with no connection, none does).
  if (!j.ok) { stopping.clear(); render(lastSessions); }
  toast(j.message || 'Stopping…', !j.ok);
  busy = false;
  refresh();
}

// Redrawn from what the page already has, so the list narrows on the keystroke
// rather than on the next poll.
document.getElementById('q').oninput = () => render(lastSessions);
// Esc clears the field before it gives up focus, which is the order someone
// pressing it wants: the first press puts the whole list back.
// The keyboard's search key has nothing left to do (the list narrows as you
// type), so it puts the keyboard away and leaves the results to look at.
// Not while a word is still being composed (Japanese, Chinese).
document.getElementById('q').onkeydown = e => {
  if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); e.target.blur(); return; }
  if (e.key !== 'Escape') return;
  if (e.target.value) { e.target.value = ''; render(lastSessions); }
  else e.target.blur();
  e.stopPropagation();
};
// The × does what Esc does, for the hands that are not on a keyboard: there is
// no Esc key on a phone, and clearing a search by selecting the text and
// deleting it is three deliberate gestures for one intention. On a touch screen
// it also puts the keyboard away, so the whole list is there to see;
// with a mouse the cursor stays in the field, so the next thing
// typed goes where it is expected.
document.getElementById('clear').onclick = () => {
  const q = document.getElementById('q');
  q.value = '';
  render(lastSessions);
  if (matchMedia('(pointer: coarse)').matches) q.blur();
  else q.focus();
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
  let unsure = false;
  if (freshDone) {
    // The rows on screen are the phone's copy: act on the session as the server has it. If the
    // server still has not answered, a Stop always asks, as the copy may call a busy session idle.
    await Promise.race([freshWait, new Promise(r => setTimeout(r, 3000))]);
    s = current(s);
    unsure = !!freshDone;
    if (what === 'stop' ? !s.live : s.live || s.starting) return;
  }
  const id = s.session_id;
  if (pending.has(id) || promoted.has(id) || stopping.has(id)) return;
  // Stopping is the one action that destroys something: the session goes away
  // and whatever it was in the middle of goes with it. A session that is idle,
  // waiting on nobody and running no command has nothing to lose, so it stops
  // straight away; anything else asks first.
  if (what === 'stop' && (unsure || !(s.status === 'idle' && !s.commands && !s.waiting))) {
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
    toTop = true;
    render(lastSessions);
  } else {
    // Same idea on the other side: the button says what the press did, from
    // the press rather than from the poll that comes after it. The matching
    // safety net, for the request that never comes back at all.
    holdHeight([id]);
    stopping.add(id);
    setTimeout(() => { stopping.delete(id); refresh(); }, 120000);
    render(lastSessions);
  }
  pending.add(id);
  const j = await post('/api/' + what, {session_id: s.session_id, title: s.title});
  pending.delete(id);
  // Neither success needs announcing: the card the press landed on says it
  // itself, reading "Starting…" at the top of the list or going grey with a
  // Resume button. A toast on top of that is a second thing to read for news
  // the eye is already on. Only failures speak up, because nothing else on
  // screen would say so, and the card goes back at once: left to the next
  // poll, it said "Starting" for as long as there was no connection.
  if (!j.ok) {
    (what === 'resume' ? promoted : stopping).delete(id);
    render(lastSessions);
    toast(j.message, true);
  }
  refresh();
}

// Every 5 s normally; every second while a card is changing (pressed Resume,
// starting, just up without its bridge, or stopping), so the card turns live
// within a second of the session being ready rather than up to 5 s after it.
function changing() {
  return promoted.size || stopping.size ||
         lastSessions.some(s => s.starting || justUp(s));
}

// Polls in a row that got no list. The list on screen then is only the last one that came, so
// a card says so: at once with no network, after a second miss otherwise (a deploy restarting
// Sessions takes a few seconds, and one missed poll is not news). Until a poll gets through they
// come every 15 s, not every second because a card was changing.
let pollFails = 0, lastAlerts = [];

// The list this phone was last shown is kept on the phone (osmosisSnap, shared by the apps, only as
// the home-screen app), so opening the app draws it at once instead of waiting a round trip for it.
// Names, order and figures are kept for a day. What a session is doing right now is live, so the
// kept rows count as not yet sure until the server answers: their state greys if the answer is late,
// and a Stop or Resume pressed meanwhile waits for it, since a session the copy calls idle may be
// busy now (an idle one stops without asking). What is only true for the moment (starting,
// compacting) is never kept. Alerts and the sign-in are never drawn from the copy.
const KEPT_FOR = 864e5, NOT_KEPT = ['starting', 'compacting'];
let keptText = null, drawnKept = null, keptWrittenAt = 0, unsureT = 0, screenStale = false, freshDone = null, freshWait = Promise.resolve();
function slimList(sessions) {
  return JSON.stringify(sessions.map(s => { const o = {...s}; for (const k of NOT_KEPT) delete o[k]; return o; }));
}
// Which cards there are, in which order and which part of the list: an answer of the same shape
// only changes cards in place, which is safe mid-opening.
const listShape = sessions => sessions.map(s => s.session_id + (s.live ? (s.helper ? ':h' : ':r') : '')).join();
// What the running sessions are doing: when the answer says the same as the copy on screen, nothing
// shown is wrong, only figures are behind.
const liveStates = sessions => JSON.stringify(sessions.filter(s => s.live)
  .map(s => [s.session_id, s.status, s.waiting, s.commands, s.error, s.limit_until]));
// Written when the list changed, at most every 30 s while it keeps changing, and when the app goes away.
function keepKept(force) {
  if (!keptText || !window.osmosisSnap || (!force && Date.now() - keptWrittenAt < 30000)) return;
  keptWrittenAt = Date.now();
  try { window.osmosisSnap.keep('sessions', keptText); } catch (e) {}
}
function forgetKept() {
  keptText = null;
  try { if (window.osmosisSnap) window.osmosisSnap.forget(); } catch (e) {}
}
function notFresh() {
  if (!freshDone) freshWait = new Promise(r => { freshDone = r; });
  screenStale = true;
  clearTimeout(unsureT);
  unsureT = setTimeout(() => { if (screenStale) document.documentElement.classList.add('unsure'); }, 150);
}
// The server has answered: actions go by its list from now on.
function dataFresh() { if (freshDone) { freshDone(); freshDone = null; } }
// ...and the screen says nothing that is out of date.
function nowFresh() {
  dataFresh();
  screenStale = false;
  clearTimeout(unsureT);
  document.documentElement.classList.remove('unsure');
}
function connAlert() {
  const offline = navigator.onLine === false;
  if (!pollFails || (pollFails < 2 && !offline)) return [];
  return [offline
    ? {key: 'offline', fixed: true, title: 'No connection', message: 'this list may be out of date.'}
    : {key: 'down', fixed: true, title: 'Sessions isn’t answering', message: 'this list may be out of date. Trying again.'}];
}

function nextPoll() {
  clearTimeout(timer);
  if (!document.hidden) {
    timer = setTimeout(refresh, pollFails >= 2 ? 15000 : pollFails ? 5000 : changing() ? 1000 : 5000);
  }
}

// The first list was asked for at the top of the page; it is taken once, and every later
// poll asks again. A boot call that failed falls back to a fresh one.
function early(name, url) {
  const b = window.__boot, p = b && b[name];
  if (p) b[name] = null;
  return p ? p.catch(() => fetch(url, {cache: 'no-store'})) : fetch(url, {cache: 'no-store'});
}

async function refresh() {
  try {
    const r = await early('sessions', '/api/sessions');
    if (r.status === 401 || r.status === 403) forgetKept();
    if (r.status === 401) { location.reload(); return; }
    if (!r.ok) throw new Error('status ' + r.status);
    const j = await r.json();
    pollFails = 0;
    if (window._askAgain) {
      window._askAgain = false;
      if (!(j.list_age <= 1.5)) window._freshT = setTimeout(refresh, 1000);
    }
    lastSessions = j.sessions || [];
    const text = slimList(lastSessions), was = drawnKept;
    if (text !== keptText) { const first = keptText === null || was !== null; keptText = text; keepKept(first); }
    if (was === null) render(lastSessions);
    else {
      drawnKept = null;
      // The same answer as the copy on screen changes nothing. One with the same cards in the same
      // places is drawn at once: only figures and states change, in place. One that moves cards is
      // drawn once the opening is over, so no card changes place mid-move, and the copy's order is
      // not held then: the server's goes straight in. Until then the states stay grey, unless the
      // answer says the same about them.
      if (text !== was) {
        const kept = JSON.parse(was);
        dataFresh();
        if (listShape(lastSessions) !== listShape(kept)) {
          if (liveStates(lastSessions) === liveStates(kept)) nowFresh();
          await new Promise(afterOpening);
        }
        drawnOrder = []; drawnGroup = new Map();
        render(lastSessions);
      }
    }
    nowFresh();
    if (!placed) placeBack();
    lastAlerts = memoryAlert(j.memory_low, lastSessions).concat(j.alerts || []);
    renderSignin(j.signin || null);
  } catch (e) {
    pollFails++;
  }
  renderAlerts(connAlert().concat(lastAlerts));
  nextPoll();
}
// Back online: ask at once rather than at the next 15 s try.
addEventListener('online', () => { if (!document.hidden) refresh(); });

// Poll while the tab is visible. A backgrounded phone tab polling every few
// seconds is how a control page quietly becomes a battery complaint.
// The drifting light behind the cards stops with it, for the same reason: a
// 48-second animation nobody is looking at is still compositing every frame.
let hiddenAt = 0, shownAt = 0;
function schedule() {
  // A return fires both the page coming back and it showing again: one ask is enough.
  if (!document.hidden && Date.now() - shownAt < 500) return;
  clearTimeout(timer);
  document.getElementById('field').classList.toggle('rest', document.hidden);
  if (document.hidden) { hiddenAt = Date.now(); return; }
  shownAt = Date.now();
  // Back after more than half a minute away: the list on screen is as old as that, so its states
  // count as not yet sure until the answer, and its "ago" labels catch up at once.
  if (hiddenAt && shownAt - hiddenAt > 30000 && lastSessions.length) { notFresh(); render(lastSessions); }
  hiddenAt = 0;
  // The server keeps its list a second old only while a page is open, so the first answer after a
  // while away may be an older copy; the fresh one is ready within the second. The answer says how
  // old it is, and only an old one is asked for again (refresh), instead of every time.
  clearTimeout(window._freshT);
  window._askAgain = true;
  refresh();
}
document.addEventListener('visibilitychange', schedule);
// Back from a session can bring this page back from the back/forward cache,
// as it was: catch up on the list at once rather than at the next poll.
addEventListener('pageshow', e => { if (e.persisted) schedule(); });

// Runs once the shared opening is over (at once when it does not play).
function afterOpening(fn) {
  const done = window.osmosisStartDone;
  if (done && typeof done.then === 'function') done.then(fn, fn); else fn();
}

// Where the list was, kept for this tab. iOS throws a home-screen app away after a while in the
// background and opening it again reloads the page, which put the list back at the top. The row at
// the top of the screen (and how far below the top it sits) and the scroll offset are kept the
// moment the list moves, at most every 100 ms and once more when it stops, and when the page goes
// away; the first draw puts the list back there. Only the offset is kept while the opening plays,
// since the rows are measured mid-move then.
const PLACE = 'sessions-place', PLACE_FOR = 3600e3;
const scroller = document.getElementById('page');
let placed = false, keptAt = 0, keepT = 0, openingOver = false, tileY = 0;
afterOpening(() => { openingOver = true; });
function topRow() {
  const top = scroller.getBoundingClientRect().top;
  for (const el of list.children) {
    if (!el.dataset.id || el.classList.contains('leaving')) continue;
    const r = el.getBoundingClientRect();
    if (r.bottom > top + 1) return {id: el.dataset.id, off: r.top - top};
  }
  return null;
}
function keepPlace() {
  clearTimeout(keepT);
  keptAt = Date.now();
  if (!placed) return;   // nothing drawn yet: the place kept from before still stands
  try {
    sessionStorage.setItem(PLACE, JSON.stringify({at: keptAt, y: scroller.scrollTop,
      row: openingOver && scroller.scrollTop > 0 ? topRow() : null}));
  } catch (e) {}
}
function keepPlaceSoon() {
  clearTimeout(keepT);
  const wait = 100 - (Date.now() - keptAt);
  if (wait <= 0) keepPlace(); else keepT = setTimeout(keepPlace, wait);
}
function placeBack() {
  placed = true;
  let p = null;
  try { p = JSON.parse(sessionStorage.getItem(PLACE) || 'null'); } catch (e) {}
  if (!p || !(p.y > 0) || Date.now() - p.at > PLACE_FOR) return;
  const el = p.row && [...list.children].find(x => x.dataset.id === p.row.id && !x.classList.contains('leaving'));
  if (el) scroller.scrollTop += el.getBoundingClientRect().top - scroller.getBoundingClientRect().top - p.row.off;
  else scroller.scrollTop = p.y;
  tileY = scroller.scrollTop;   // the list put back where it was is not a scroll down
}
// The corner tiles go away after 12 px of scrolling down and comes back after 12 px up,
// or within 40 px of the top or the end, where nothing scrolls under it any more.
const tile = document.getElementById('app');
function tileAside() {
  const y = scroller.scrollTop, end = scroller.scrollHeight - scroller.clientHeight;
  let away = tile.classList.contains('away');
  if (y < 40 || y > end - 40) { away = false; tileY = y; }
  else if (y - tileY > 12) { away = true; tileY = y; }
  else if (tileY - y > 12) { away = false; tileY = y; }
  else if (away ? y > tileY : y < tileY) tileY = y;
  tile.classList.toggle('away', away);
  stopTile.classList.toggle('away', away);
  for (const id of ['signin', 'pushask']) document.getElementById(id).classList.toggle('away', away);
}
scroller.addEventListener('scroll', keepPlaceSoon, {passive: true});
scroller.addEventListener('scroll', tileAside, {passive: true});
addEventListener('pagehide', keepPlace);
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) return;
  keepPlace(); keepKept(true);
  // Gone to another app (the Claude app, most likely): a card lit up to be
  // opened has done its job and does not pulse on for whoever comes back.
  if (readyToOpen) { readyToOpen = null; document.querySelector('.row.go')?.classList.remove('go'); }
});
addEventListener('pagehide', () => keepKept(true));

// Opened from the home screen: the list this phone was last shown goes up at once, and the opening
// starts on it instead of on the grey placeholders; the server's answer then updates it in place.
(() => {
  let t = null;
  try { t = window.osmosisSnap ? window.osmosisSnap.get('sessions', KEPT_FOR) : null; } catch (e) {}
  if (!t) return;
  try {
    const kept = JSON.parse(t);
    if (!Array.isArray(kept) || !kept.length) return;
    keptText = t; drawnKept = t; lastSessions = kept;
    notFresh();
    render(kept);
    placeBack();
    window.osmosisSnap.drawn();
  } catch (e) {}
})();

schedule();

// Plan usage: Health's limit rings under a heading that opens them. Health
// re-reads the quota once a minute, so asking more often would only fetch the
// same numbers again.
(() => {
  const box = document.getElementById('quota'), head = document.getElementById('quota-head');
  const chips = document.getElementById('quota-chips'), rings = document.getElementById('rings');
  let qtimer, open = true;
  // Open on every opening of the page; a tap on the small rings opens it, a tap anywhere on the
  // open rings folds it.
  const toggle = () => {
    open = !open;
    box.classList.toggle('open', open);
    head.setAttribute('aria-expanded', String(open));
  };
  head.onclick = toggle;
  box.querySelector('.qi').onclick = () => { if (open) toggle(); };
  // The row of rings is Health's shared one (usage.js): which limits, their rings, and how each
  // fares. Only the folded heading is this page's: a small copy of each ring, drawn by the same file.
  const draw = L => {
    rings.update(L);
    const wins = rings.windows, R = customElements.get('usage-ring');
    chips.innerHTML = wins.map(w => '<span class="' + (w.ok ? w.state : 'none') + '">' + R.mini(w.left)
      + (w.ok ? w.left + '%' : '—') + '</span>').join('');
    const low = wins.filter(w => w.state).map(w => w.name);
    head.setAttribute('aria-label', 'Usage' + (low.length ? ', running low: ' + low.join(', ') : ''));
    box.hidden = false;
  };
  const unskel = () => { const k = document.getElementById('quotaskel'); if (k) k.remove(); };
  // The ring comes from Health's usage.js, which the phone keeps and refreshes
  // behind the page: the first opening after the ring was added can still run
  // the old copy. Then the section stays away until the next opening.
  const ready = Promise.race([customElements.whenDefined('usage-rings').then(() => true),
    new Promise(ok => setTimeout(() => ok(false), 5000))]);
  // The last reading, kept on the phone like the list, goes up as soon as the ring can draw, so the
  // opening does not wait on the placeholder; the fresh reading then moves the rings over.
  // Under half an hour old only: Health reads the usage once a minute.
  let answered = false, keptShown = false;
  try {
    const t = window.osmosisSnap ? window.osmosisSnap.get('limits', 1800e3) : null;
    const L = t && JSON.parse(t);
    if (L && L.fetched > 0) customElements.whenDefined('usage-rings').then(() => {
      if (answered) return;
      try { draw(L); unskel(); keptShown = true; } catch (e) {}
    });
  } catch (e) {}
  // The rings' script this page runs, by its tag; Health's current one comes with every reading.
  const ringTag = (/[?&]v=([0-9a-f]+)/.exec((document.querySelector('script[src^="/usage.js"]') || {}).src || '') || [])[1];
  const load = async (back) => {
    try {
      const r = await early('limits', '/api/limits');
      if (r.status === 401 || r.status === 403) forgetKept();
      if (!r.ok) return;
      const j = await r.json(), L = j.limits;
      // Back at the front with an old ring (Health changed it meanwhile): open again, as a fresh
      // open would. Only when coming back, never under the user's eyes.
      if (back && ringTag && j.ring && j.ring !== ringTag) { location.reload(); return; }
      answered = true;
      if (!L || !(L.fetched > 0)) { box.hidden = true; return; }
      try { if (window.osmosisSnap) window.osmosisSnap.keep('limits', JSON.stringify(L)); } catch (e) {}
      if (!(await ready)) return;
      // Over the kept reading the rings move once the opening is over, not mid-move.
      if (keptShown) await new Promise(afterOpening);
      draw(L);
    } catch (e) { /* no rings are better than wrong ones */ }
    finally { unskel(); }
  };
  const go = () => {
    clearInterval(qtimer);
    if (!document.hidden) { load(back); qtimer = setInterval(load, 60000); }
  };
  let back = false;
  document.addEventListener('visibilitychange', () => { back = true; go(); });
  go();
})();
</script>
"""

# The page is the same bytes until the next release, so a repeat open only asks whether it
# changed (a 304 instead of ~38 KB) and, unlike no-store, lets the browser keep it in its
# back/forward cache: Back from a session lands where the list was, not on a reload at the top.
# private: never kept by a shared cache. A 304 is only sent after the login check (_allowed).
# Cloudflare drops every ETag on an HTML page (it may rewrite HTML) but passes Last-Modified, so
# the phone revalidates with If-Modified-Since. That date is when this process started, not the
# file's: a rollback to an older server.py then still counts as newer, never as a 304.
# The stylesheet holds up the first frame, and it used to be fetched again on every open (no-store).
# The page now names each of its own files with a tag of that file's bytes, and a request carrying
# the current tag is kept for a year: a release that changes the file changes the tag, and so the
# address. A request without the tag (the launcher and Health read /brand.css) is answered as before.
def _tag(raw):
    return hashlib.sha256(raw if isinstance(raw, bytes) else raw.encode()).hexdigest()[:10]


STATIC_TAGS = {'/brand.css': _tag(BRAND_CSS), '/favicon.svg': _tag(FAVICON),
               '/favicon.png': _tag(ICON_PNGS['/favicon.png'])}
IMMUTABLE = 'private, max-age=31536000, immutable'
USAGE_JS_CACHE = 'private, max-age=0, stale-while-revalidate=2592000'


def tag_files(html):
    """The page with its own files' addresses carrying their tags."""
    for path, tag in STATIC_TAGS.items():
        html = html.replace(f'href="{path}"', f'href="{path}?v={tag}"')
    return html


def static_cache(path, query):
    """A year for an address with the file's current tag, else not kept (as before)."""
    tag = STATIC_TAGS.get(path)
    return IMMUTABLE if tag and parse_qs(query).get('v') == [tag] else 'no-store'


def page_policy(html):
    """What the browser may load and run for this page (its Content-Security-Policy).

    This page starts sessions that can do anything on the server, so text that somehow got into it (a session's
    title, a reply) must never run. Only the scripts written in the page itself, each named by its fingerprint,
    this host's files and the shared ones on the bare domain run; anything put in later does not."""
    prints = ' '.join("'sha256-" + base64.b64encode(hashlib.sha256(s.encode()).digest()).decode() + "'"
                      for s in re.findall(r'<script>(.*?)</script>', html, re.S))
    root = f'https://{BASE_DOMAIN}'
    return ("default-src 'none'; "
            f"script-src 'self' {root} {prints}; "
            "style-src 'self' 'unsafe-inline'; font-src 'self'; img-src 'self' data:; "
            # The shared opening script tells one of the site's apps how long each opening took.
            f"connect-src 'self' {root} https://*.{BASE_DOMAIN}; manifest-src 'self'; worker-src 'self'; "
            f"form-action 'self'; base-uri 'none'; frame-ancestors 'self' {root}")


PAGE = tag_files(PAGE)
PAGE_POLICY = page_policy(PAGE)
PAGE_ETAG = 'W/"' + hashlib.sha256((PAGE_POLICY + PAGE).encode()).hexdigest()[:20] + '"'
PAGE_CACHE = 'private, no-cache'
PAGE_STARTED = int(time.time())
PAGE_MODIFIED = email.utils.formatdate(PAGE_STARTED, usegmt=True)


USAGE_JS_TAG = '<script src="/usage.js" defer></script>'


def page_now():
    """The page as sent now, with its ETag and the time it last changed.

    The usage rings' script is named with the tag of Health's current file, so when Health
    changes the ring the page counts as changed too: the phone's next open fetches the page,
    sees a new address and runs the new ring, where an untagged script ran its old copy first."""
    js = _usage_js['value']
    if not js:
        return PAGE, PAGE_ETAG, PAGE_STARTED
    tag = _tag(js)
    return (PAGE.replace(USAGE_JS_TAG, f'<script src="/usage.js?v={tag}" defer></script>'),
            PAGE_ETAG[:-1] + '-' + tag + '"', max(PAGE_STARTED, _usage_js['changed']))


def page_unchanged(if_none_match, if_modified_since, etag=None, changed=None):
    """Whether a browser's copy of the page is this one, so a 304 will do.

    If-None-Match wins when sent (RFC 9110 13.2.2); otherwise the date must be no older than
    this process's start, or the last change of the rings' script."""
    if if_none_match:
        return etag_matches(if_none_match, etag or PAGE_ETAG)
    if not if_modified_since:
        return False
    try:
        since = email.utils.parsedate_to_datetime(if_modified_since).timestamp()
    except (TypeError, ValueError, IndexError, OverflowError):
        return False
    return since >= (changed or PAGE_STARTED)


def etag_matches(header, etag):
    """Whether an If-None-Match header names this ETag, weak or with a proxy's encoding suffix."""
    if not header:
        return False
    if header.strip() == '*':
        return True
    bare = etag.removeprefix('W/').strip('"')
    for tag in header.split(','):
        tag = tag.strip()
        if tag.startswith('W/'):
            tag = tag[2:]
        tag = tag.strip('"')
        if tag == bare or tag.startswith(bare + '-'):   # Caddy's encode adds "-zstd" / "-gzip"
            return True
    return False


# ------------------------------------------------------------------ routes --

# Every route this server answers and what it takes to reach it: PUBLIC, or a privilege. The check
# runs once for every request before any route (Handler.parse_request), and a method and path not
# listed here is answered 404, so a route added later can't be reached until it is listed.
# tests/test_route_table.py fails if a path compared in a do_* method is missing here.
PUBLIC = 'public'
SESSION_CONTROL = 'session:control'
ROUTES = {
    # Public: one string or one picture each, which a browser or a phone fetches before anyone has
    # signed in (the tab icon, the home-screen app, the version chip, the deployer's probe).
    ('GET', '/healthz'): PUBLIC,
    ('GET', '/api/version'): PUBLIC,
    ('GET', '/version.json'): PUBLIC,
    ('GET', '/favicon.svg'): PUBLIC,
    ('GET', '/brand.css'): PUBLIC,
    ('GET', '/manifest.json'): PUBLIC,
    ('GET', '/sw.js'): PUBLIC,
    **{('GET', p): PUBLIC for p in ICON_PNGS},
    **{('GET', p): PUBLIC for p in FONTS},
    # Everything else is the control surface itself.
    ('GET', '/'): SESSION_CONTROL,
    ('GET', '/api/sessions'): SESSION_CONTROL,
    ('GET', '/api/limits'): SESSION_CONTROL,
    ('GET', '/usage.js'): SESSION_CONTROL,
    ('POST', '/api/dismiss'): SESSION_CONTROL,
    ('POST', '/api/new'): SESSION_CONTROL,
    ('POST', '/api/resume'): SESSION_CONTROL,
    ('POST', '/api/stop'): SESSION_CONTROL,
    ('POST', '/api/stop-all'): SESSION_CONTROL,
    ('POST', '/api/signin/start'): SESSION_CONTROL,
    ('POST', '/api/signin/code'): SESSION_CONTROL,
    ('GET', '/api/push/key'): SESSION_CONTROL,
    ('POST', '/api/push/subscribe'): SESSION_CONTROL,
}
# (method, path prefix, privilege) for a family of paths. None so far.
ROUTE_PREFIXES = ()


def route_privilege(method, path):
    """PUBLIC, the privilege the route needs, or None when there is no such route."""
    need = ROUTES.get((method, path))
    if need is None:
        for m, prefix, p in ROUTE_PREFIXES:
            if m == method and path.startswith(prefix):
                return p
    return need


# What someone signed in without any of this service's privileges sees: the same room as the page,
# with one tile. The logo is the favicon's own drawing, put in the page so the page paints it for the look
# it is in: as a picture it picked by itself, on the iPhone sometimes the light-page colour on dark.
NO_ACCESS_PAGE = r"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<!-- The page's own background, before anything else arrives, so iOS never shows a blank light frame while it opens. -->
<style>html{background:#190D07}@media (prefers-color-scheme: light){html{background:#F3E1D7}}</style>
<!-- Opening from the home screen: the parts settle into place like iOS after unlocking; light mode fades up from dark. -->
<!-- The shared scripts come from the site's main domain: this page's address without its first part
     (app.example.org loads them from example.org). The page works without them. -->
<script>window.osmosisRoot = 'https://' + location.hostname.replace(/^[^.]+\./, '');
document.write('<script src="' + osmosisRoot + '/osmosis-start.js?2"><\/script>');</script>
<meta name="theme-color" content="#F3E1D7" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#190D07" media="(prefers-color-scheme: dark)">
<meta name="robots" content="noindex">
<link rel="stylesheet" href="/brand.css">
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<link rel="icon" type="image/png" sizes="32x32" href="/favicon.png">
<!-- The font comes from here, not Google, fetched with the page. "optional" with the preload: the first frame waits the moment it takes, and the text never swaps font (and shifts) once drawn. -->
<link rel="preload" href="/fonts/manrope-v23-latin.woff2" as="font" type="font/woff2" crossorigin>
<style>@font-face { font-family: 'Manrope'; src: url('/fonts/manrope-v23-latin.woff2') format('woff2'); font-weight: 200 800; font-display: optional; }</style>
<title>Sessions</title>
<style>
@property --dip{syntax:'<number>';inherits:false;initial-value:1}
:root{--night:#190D07;--text:#F7EDE7;--soft:#BB9D8D;--rose:var(--brand,#CB6620);
  --violet:#7C5CFF;--orchid:#C9593D;--on-rose:#190D07;
  --lift:255,255,255;--card:rgb(56,37,27);--card-shadow:none;--field-opacity:.42;color-scheme:light dark}
@media (prefers-color-scheme:light){:root{--night:#F3E1D7;--text:#28160B;--soft:#6B5143;
  --rose:var(--brand-ink,#984B18);--on-rose:#FFFFFF;--lift:68,28,2;
  --card:rgb(255,252,250);
  --card-shadow:0 1px 2px rgba(79,33,0,.05),0 8px 24px rgba(79,33,0,.07);--field-opacity:.3}}
*{box-sizing:border-box}
:focus-visible{outline:2px solid var(--rose);outline-offset:2px}
html,body{margin:0}
html{background:var(--night)}
body{background:var(--night);color:var(--text);
  font-family:'Manrope',system-ui,-apple-system,sans-serif;font-weight:500;
  font-size:16px;line-height:1.5;-webkit-font-smoothing:antialiased;
  min-height:calc(100vh / var(--z, 1));min-height:calc(100dvh / var(--z, 1));display:grid;place-items:center;overflow-x:hidden;
  padding:calc(24px + env(safe-area-inset-top)) calc(16px + env(safe-area-inset-right))
          calc(72px + env(safe-area-inset-bottom)) calc(16px + env(safe-area-inset-left));
  -webkit-tap-highlight-color:transparent}
.field{position:fixed;inset:-25%;z-index:0;pointer-events:none;
  background:
    radial-gradient(28% 32% at 24% 22%, color-mix(in srgb, var(--violet) 44%, transparent) 0%, transparent 70%),
    radial-gradient(28% 32% at 76% 24%, color-mix(in srgb, var(--rose)   44%, transparent) 0%, transparent 70%),
    radial-gradient(26% 30% at 28% 80%, color-mix(in srgb, var(--orchid) 42%, transparent) 0%, transparent 70%),
    radial-gradient(26% 30% at 76% 82%, color-mix(in srgb, var(--violet) 40%, transparent) 0%, transparent 70%);
  filter:blur(46px) saturate(125%);opacity:var(--field-opacity)}
.tile{position:relative;z-index:1;width:100%;max-width:360px;text-align:center;
  padding:28px 20px 20px;border-radius:24px;background:var(--card);
  box-shadow:var(--card-shadow)}
.tile>svg{display:block;width:56px;height:56px;margin:0 auto 12px}
h1{margin:0;font-size:28px;font-weight:800;letter-spacing:-.03em;line-height:1.15}
.who{display:inline-flex;align-items:center;gap:7px;max-width:100%;margin-top:10px}
.who svg{flex:none;width:16px;height:16px;color:var(--soft)}
.who span{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
p{margin:4px 0 24px;color:var(--soft)}
.out{display:flex;align-items:center;justify-content:center;gap:8px;height:50px;
  border-radius:999px;text-decoration:none;font-size:16px;font-weight:600;color:var(--on-rose);
  background:var(--rose);touch-action:manipulation;
  scale:var(--dip);transition:background .18s cubic-bezier(.2,.8,.2,1),--dip .11s cubic-bezier(.2,.8,.2,1)}
.out svg{width:18px;height:18px}
.out:active{--dip:.97}
@media (hover:hover) and (pointer:fine){
.out:hover{background:color-mix(in srgb,var(--rose) 88%,var(--text))}}
@media (prefers-reduced-motion:reduce){.out{transition:none}}
/* Big monitors and TVs: the page grows as a whole to fill the screen. Under zoom,
   vw and vh still measure the real screen, so any size taken straight from them is divided by --z. */
html{--z:1}
@media (min-width:1800px) and (min-height:1000px){html{zoom:1.25;--z:1.25}}
@media (min-width:2160px) and (min-height:1200px){html{zoom:1.5;--z:1.5}}
@media (min-width:2520px) and (min-height:1400px){html{zoom:1.75;--z:1.75}}
@media (min-width:2880px) and (min-height:1600px){html{zoom:2;--z:2}}
@media (min-width:3600px) and (min-height:2000px){html{zoom:2.5;--z:2.5}}
</style>
<div class="field" aria-hidden="true"></div>
<main class="tile">
  __LOGO__
  <h1>Sessions</h1>
  <div class="who" title="Signed in as"><svg viewBox="0 0 24 24" aria-hidden="true" fill="none"
    stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="8" r="4"/>
    <path d="M4 21c0-4.4 3.6-7 8-7s8 2.6 8 7"/></svg><span>__WHO__</span></div>
  <p>Ask the owner for access.</p>
  <a class="out" href="__LOGOUT__"><svg viewBox="0 0 24 24" aria-hidden="true" fill="none"
    stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
    <path d="M14 4h4a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-4M10 16l-4-4 4-4M6 12h10"/></svg>Sign out</a>
</main>
<div id="osmosis-ver" data-src="/version.json">__OSMOSIS_VERSION__</div>
<script>document.write('<script src="' + osmosisRoot + '/osmosis-badge.js"><\/script>');</script>
<script>(function () { var s = document.createElement('script'); s.src = osmosisRoot + '/osmosis-fit.js'; s.defer = true; document.head.appendChild(s); })();</script>
<script>document.addEventListener('touchstart', () => {}, {passive: true});</script>
"""


NO_ACCESS_PAGE = tag_files(NO_ACCESS_PAGE).replace('__LOGO__', FAVICON.replace('<svg ', '<svg aria-hidden="true" ', 1))
NO_ACCESS_POLICY = page_policy(NO_ACCESS_PAGE)


def no_access_page(user, here):
    logout = AUTH_URL.rstrip('/') + '/logout?next=' + quote(here, safe='')
    values = {'WHO': html.escape(user), 'LOGOUT': html.escape(logout)}
    # One pass, so a name that happens to contain a marker is not filled in again.
    return re.sub(r'__(WHO|LOGOUT)__', lambda m: values[m.group(1)], NO_ACCESS_PAGE)


# ----------------------------------------------------------------- handler --

# The header vps-health's session-name lookup carries (see Handler._names_lookup).
NAMES_HEADER = 'X-Session-Names'


class Handler(BaseHTTPRequestHandler):
    server_version = 'session-controller'
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):     # keep the journal for real events
        pass

    # -- helpers ------------------------------------------------------------
    def _cookie(self):
        for part in self.headers.get('Cookie', '').split(';'):
            k, _, v = part.strip().partition('=')
            if k == COOKIE_NAME:
                return v
        return None

    def _authed(self):
        return signed_in(self._cookie()) is not None

    def _names_lookup(self, path):
        """Whether this is vps-health's lookup of session names, the one read let in without a login.

        It comes straight at the loopback port (no forwarded headers, which Caddy always adds), asks only
        /api/sessions, and carries a header of its own. A server elsewhere on the VPS that can be talked into
        fetching an address (a picture link in a mail, a shop link) sends no such header, so it cannot use this
        to read the list; and what this answers is only each session's name and ids.
        """
        return (self.command == 'GET' and path == '/api/sessions' and not self._proxied()
                and bool(self.headers.get(NAMES_HEADER)))

    def _proxied(self):
        """Whether this arrived through Caddy rather than straight at the port.

        The deployer probes the loopback port directly with no forwarded
        headers; that probe must not be answered with a login redirect, or a
        healthy service reads as down. Anything from a browser comes via the
        proxy and is authenticated normally.
        """
        return bool(self.headers.get('X-Forwarded-For')
                    or self.headers.get('X-Forwarded-Proto'))

    def _send(self, code, body, ctype='application/json', extra=None, cache='no-store'):
        raw = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', cache)
        for k, v in (extra or {}):
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':      # a HEAD reply has no body, or it is read as the next reply
            self.wfile.write(raw)

    def _static_cache(self):
        u = urlparse(self.path)
        return static_cache(u.path, u.query)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj))

    def _foreign_origin(self):
        """Whether the request names a page on another host as its origin ("null" counts)."""
        origin = self.headers.get('Origin')
        if origin is None:
            return False
        host = (self.headers.get('Host') or '').rsplit(':', 1)[0].lower()
        try:
            return (urlparse(origin.strip()).hostname or '') != host or not host
        except ValueError:
            return True

    def _here(self):
        proto = self.headers.get('X-Forwarded-Proto', 'https')
        host = self.headers.get('X-Forwarded-Host') or self.headers.get(
            'Host', 'session.' + BASE_DOMAIN)
        return f'{proto}://{host}{self.path}'

    def _allowed(self):
        """Whether this request may go on to its route; if not, the refusal has been sent.

        Runs for every request, whatever its method, before any do_* method is looked up, so a
        route or a whole method nobody listed in ROUTES can't be reached.
        """
        path = urlparse(self.path).path
        self._names_only = False
        need = route_privilege(self.command, path)
        if need is None:
            self._send(404, 'not found', 'text/plain')
            return False
        if need == PUBLIC:
            return True
        # vps-health's session-name lookup is answered without a login, with names and ids only.
        # Anything else straight at the loopback port needs the login like everything through Caddy.
        if self._names_lookup(path):
            self._names_only = True
            return True
        cookie = self._cookie()
        who = signed_in(cookie)
        if who is None:
            if self._proxied() and not path.startswith('/api/'):
                self.send_response(302)
                self.send_header('Location', AUTH_URL + '?next=' + quote(self._here(), safe=''))
                # Never kept: a phone reopening a kept redirect would be sent to sign in when it is not needed.
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', '0')
                self.end_headers()
            else:
                self._json(401, {'ok': False, 'error': 'not signed in'})
            return False
        user, owner, privileges = who
        # Only the owner holds everything. Anyone else keeps only plain "app:action" names, so a
        # wrong row in the sign-in service ("*", "session:*") can never stand in for the owner.
        held = ['*'] if owner else [p for p in privileges if PLAIN_PRIVILEGE.fullmatch(p)]
        if has_privilege(held, need):
            return True
        # Signed in, so never back to the login page: that would only send them here again.
        if has_privilege(held, SERVICE_PREFIX + ':*'):
            self._json(403, {'ok': False, 'error': 'not allowed'})
        elif 'text/html' in self.headers.get('Accept', ''):
            self._send(403, no_access_page(user, self._here()), 'text/html; charset=utf-8',
                       extra=[('Content-Security-Policy', NO_ACCESS_POLICY)])
        else:
            self._json(403, {'error': 'no access'})
        return False

    def parse_request(self):
        # Read the whole body before any route runs. Caddy reuses this connection for the next
        # visitor, so a reply sent without reading the body (a refused login, a GET that carried
        # one) left those bytes to be parsed as the start of *their* request - with their login
        # cookie attached. An anonymous GET could plant /api/sessions, which then
        # ran with the next visitor's login. A body too big to read, or chunked, ends the connection.
        if not super().parse_request():
            return False
        self._raw_body = b''
        try:
            n = int(self.headers.get('Content-Length', '0') or '0')
        except ValueError:
            n = -1
        if self.headers.get('Transfer-Encoding') or n < 0 or n > 64_000:
            self.close_connection = True
        elif n:
            try:
                self._raw_body = self.rfile.read(n)
            except OSError:
                self.close_connection = True
        # Who may reach what is decided here, once, after the body is read and before any do_*
        # method is looked up. False ends this request (its reply is sent); the connection stays
        # usable for the next one.
        return self._allowed()

    def _body(self):
        if not self._raw_body:
            return {}
        try:
            data = json.loads(self._raw_body.decode())
        except ValueError:
            return {}
        # Every route reads only text fields from an object. Anything else (a list, a number, a
        # field that is not text) used to fail half-way and drop the connection without a reply.
        if not isinstance(data, dict):
            return {}
        return {k: v for k, v in data.items() if isinstance(v, str)}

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
            return self._send(200, FAVICON, 'image/svg+xml', cache=self._static_cache())
        if path == '/brand.css':
            return self._send(200, BRAND_CSS, 'text/css; charset=utf-8', cache=self._static_cache())
        # Same for the home-screen app's manifest and icons: a phone fetches them without the
        # login cookie when the page is added to its home screen.
        if path in ICON_PNGS:
            return self._send(200, ICON_PNGS[path], 'image/png', cache=self._static_cache())
        if path in FONTS:
            return self._send(200, FONTS[path], 'font/woff2', cache=FONT_CACHE)
        if path == '/manifest.json':
            return self._send(200, MANIFEST, 'application/manifest+json')
        # The phone fetches the notification worker by itself, now and then, without a page open.
        if path == '/sw.js':
            return self._send(200, PUSH_WORKER, 'application/javascript; charset=utf-8')
        # Everything below was let through by the route table (Handler._allowed).
        if path == '/':
            page, etag, changed = page_now()
            modified = email.utils.formatdate(changed, usegmt=True)
            if page_unchanged(self.headers.get('If-None-Match'), self.headers.get('If-Modified-Since'),
                              etag, changed):
                self.send_response(304)
                self.send_header('ETag', etag)
                self.send_header('Last-Modified', modified)
                self.send_header('Cache-Control', PAGE_CACHE)
                self.end_headers()
                return None
            return self._send(200, page, 'text/html; charset=utf-8', cache=PAGE_CACHE,
                              extra=[('ETag', etag), ('Last-Modified', modified),
                                     ('Content-Security-Policy', PAGE_POLICY)])
        if path == '/api/sessions':
            try:
                sessions = list_sessions_cached()
            except Exception as e:
                log(f'/api/sessions failed: {e!r}')
                return self._json(500, {'ok': False, 'error': str(e)})
            if self._names_only:
                return self._json(200, {'ok': True, 'sessions': [
                    {k: s.get(k, '') for k in ('title', 'session_id', 'bridge_id')} for s in sessions]})
            avail = available_mem_mb()
            headroom = container_headroom_mb(droppable=True)
            return self._json(200, {
                'ok': True,
                'sessions': sessions,
                # How old the list is, so the page asks again only when it was not fresh.
                'list_age': round(max(0.0, time.time() - _LIST_CACHE['at']), 1),
                'available_mb': avail,
                'headroom_mb': headroom,
                'memory_low': memory_low(headroom, avail),
                'alerts': alerts(),
                'signin': signin_status(),
                'retention': retention_text(),
            })
        if path == '/api/limits':
            # Only a valid login is passed on to Health, never whatever a
            # caller on the loopback port happened to send.
            cookie = self._cookie() if self._authed() else None
            js = _usage_js['value']
            return self._json(200, {'ok': True, 'limits': plan_limits(cookie), 'ring': _tag(js) if js else None})
        if path == '/api/push/key':
            try:
                return self._json(200, {'ok': True, 'key': push_key()})
            except (ImportError, OSError, ValueError) as e:
                log(f'push: no key: {e!r}')
                return self._json(500, {'ok': False, 'error': 'no key'})
        if path == '/usage.js':
            js = usage_bar_js()
            if not js:
                return self._send(503, 'usage bar unavailable', 'text/plain')
            # Asked for with the current file's tag (the page names it so), it is kept a year: a new
            # file is a new address. Without a tag or with an old one, as before.
            tagged = parse_qs(urlparse(self.path).query).get('v') == [_tag(js)]
            return self._send(200, js, 'application/javascript; charset=utf-8',
                              cache=IMMUTABLE if tagged else USAGE_JS_CACHE)
        return self._send(404, 'not found', 'text/plain')

    def do_POST(self):
        path = urlparse(self.path).path
        # The route table has already asked for the login and session:control (Handler._allowed),
        # also on the loopback port: reading is open there, but changing anything never is, or any
        # process on the VPS could start or stop sessions just by leaving out the forwarded headers.
        # The login cookie covers every site under the domain, so a page on any of them (some are
        # public) could otherwise start or stop sessions from the visitor's browser. Only this
        # page's own requests may change anything. An older browser that leaves the header out
        # still names its page in Origin, so a foreign Origin is refused too; tools that send
        # neither header still pass. Same rule as vps-health's sameOriginOnly.
        sfs = self.headers.get('Sec-Fetch-Site', '')
        if (sfs != 'same-origin') if sfs else self._foreign_origin():
            return self._json(403, {'ok': False, 'error': 'cross-origin request refused'})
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
        elif path == '/api/signin/start':
            ok, message = signin_start()
        elif path == '/api/signin/code':
            ok, message = signin_finish(body.get('code') or '')
        elif path == '/api/push/subscribe':
            ok, message = push_subscribe(body.get('endpoint') or '', body.get('p256dh') or '', body.get('auth') or '')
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
    missing = [k for k, v in (('CONTAINER', CONTAINER), ('BASE_DOMAIN', BASE_DOMAIN)) if not v]
    if missing:
        sys.exit('session-controller needs these settings: ' + ', '.join(missing))
    log(f'session-controller {VERSION} listening on :{PORT}')
    _load_alerts()
    _load_limit_waits()
    threading.Thread(target=_limit_loop, daemon=True).start()
    threading.Thread(target=_context_loop, daemon=True).start()
    threading.Thread(target=_list_loop, daemon=True).start()
    threading.Thread(target=_usage_js_loop, daemon=True).start()
    threading.Thread(target=_signin_watch_loop, daemon=True).start()
    Server(('127.0.0.1', PORT), Handler).serve_forever()


if __name__ == '__main__':
    main()
