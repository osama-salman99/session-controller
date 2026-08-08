#!/usr/bin/env bash
# Deploy session-controller to the VPS and verify it came back.
#
# There is no CI for this service yet (it is not in vps-health's
# deploy-config.json), so this script IS the deploy. It is deliberately
# idempotent: run it as often as you like.
set -euo pipefail

HOST="${HOST:-vps}"
DEST=/opt/session-controller
UNIT=session-controller
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "==> syncing to $HOST:$DEST"
ssh "$HOST" "mkdir -p $DEST"
scp -q "$here/server.py" "$here/launcher.py" "$HOST:$DEST/"

echo "==> installing unit"
scp -q "$here/systemd/$UNIT.service" "$HOST:/etc/systemd/system/"
ssh "$HOST" "systemctl daemon-reload && systemctl enable --now $UNIT && systemctl restart $UNIT"

echo "==> verifying"
sleep 2
# Straight at the loopback port: no X-Forwarded-* headers, so this is the path
# that deliberately skips the SSO redirect. A 200 here means the server is up;
# it says nothing about Caddy, which is checked separately below.
ssh "$HOST" "curl -sf -o /dev/null -w 'healthz %{http_code}\n' http://127.0.0.1:8221/healthz"
# Through Caddy, resolving the name locally so this works before public DNS
# exists. 302 to the login is the CORRECT answer for an unauthenticated request.
ssh "$HOST" "curl -sk --resolve session.example.test:443:127.0.0.1 \
  -o /dev/null -w 'vhost %{http_code} -> %{redirect_url}\n' https://session.example.test/"
ssh "$HOST" "systemctl is-active $UNIT"
echo "==> done"
