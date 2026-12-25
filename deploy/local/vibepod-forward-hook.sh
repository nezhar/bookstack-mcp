#!/bin/sh
# Claude Code SessionStart hook (.claude/settings.json): inside a VibePod agent container on
# the local stack's network, start deploy/local/vibepod_forward.py in the background, so
# bookstack-mcp.localhost:8000 also reaches the MCP server in a client that takes every name
# under .localhost for loopback without asking Docker's DNS.
# Anywhere else it does nothing: outside a container, without python3, when the name
# bookstack-mcp does not resolve, or when something already listens on localhost:8000
# (a forwarder from an earlier session, or the stack's own published port).
# It never fails the session: every path exits 0.

[ -f /.dockerenv ] || exit 0
command -v python3 >/dev/null 2>&1 || exit 0
python3 -I - <<'PY' >/dev/null 2>&1 || exit 0
import socket, sys
socket.getaddrinfo("bookstack-mcp", 8000)
probe = socket.socket()
probe.settimeout(1)
sys.exit(0 if probe.connect_ex(("127.0.0.1", 8000)) else 1)
PY

dir=$(cd "$(dirname "$0")" && pwd)
log="${TMPDIR:-/tmp}/bookstack-mcp-vibepod-forward.log"
nohup python3 -I "$dir/vibepod_forward.py" \
    8000=bookstack-mcp:8000 \
    </dev/null >>"$log" 2>&1 &
exit 0
