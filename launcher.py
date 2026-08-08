"""Start `claude` under a real pty, fully detached.

Runs INSIDE the workspace container (the server shells it in with
`docker exec -d … python3 -c <this, base64'd>`). It exists because
`claude --resume … --remote-control` refuses to run without a terminal — with
no tty it falls through to non-interactive mode and dies with "No deferred
tool marker found in the resumed session".

The obvious `script -qec … /dev/null` gets a pty too, but it also copies its
own stdin into the pty, and a detached launch has no stdin — leaving its
survival across EOF up to the util-linux version. pty.fork() gives the child a
controlling terminal without caring about stdin at all, so the behaviour is the
same whether a human or the server started it.

argv is passed straight through to claude. That matters beyond convenience: the
running process's argv (`claude --resume <id> …`) is a liveness signal the
server can read without trusting anything the session wrote down.

CLAUDE_BIN picks the binary. It is not optional in practice — this VPS has two
installs (/usr/bin/claude, older, is what a bare `docker exec` PATH resolves;
~/.npm-global/bin/claude is what every real session runs) and resuming a
transcript with the older one is not a thing to leave to PATH order. argv[0]
stays the bare name so the process still looks like every other claude in `ps`.
"""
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

# Drain the pty. Not for the output — nobody reads it — but because a full
# buffer would block the child mid-render. Ends when claude does.
while True:
    try:
        if not os.read(fd, 65536):
            break
    except OSError:
        break
try:
    os.waitpid(pid, 0)
except OSError:
    pass
