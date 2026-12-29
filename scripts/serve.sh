#!/usr/bin/env bash
# Publish the world server to the tailnet over HTTPS — the default way onto the Quest (docs/running.md
# Part 4, Option A). One fixed address that never changes:
#   https://<this-mac>.<tailnet>.ts.net/            (Conjure owns :443 on the tailnet name)
#
# Idempotent and quick: creates the serve if it's missing, leaves it if it already points at Conjure, and
# exits. The serve persists in tailscaled (across reboots) until `tailscale serve --https=443 off`.
# Refuses to overwrite a :443 serve that points somewhere else. Sibling projects use their own https
# ports (PhotoGlide :8090, playcanvas-unpack :8088, splat-lab :5180) and are never touched here.
#
# Usage:  ./scripts/serve.sh          (serves CONJURE_PORT, default 8080)
# Needs:  Tailscale on the Mac and the Quest, same tailnet, HTTPS certificates enabled in the admin console.
set -uo pipefail
cd "$(dirname "$0")/.."

PORT="${CONJURE_PORT:-8080}"
TS="$(command -v tailscale || echo /Applications/Tailscale.app/Contents/MacOS/Tailscale)"
if [ ! -x "$TS" ]; then
  echo "tailscale not found. Install it (macOS: the app; Fedora: docs/specs/install.md §9) — see docs/running.md." >&2
  exit 1
fi

# This machine's MagicDNS name, without the trailing dot.
HOST="$("$TS" status --json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null)"
if [ -z "$HOST" ]; then
  echo "!! Tailscale isn't up on this machine (no MagicDNS name). Run 'tailscale up' and sign in." >&2
  exit 1
fi

# What :443 proxies to now, if anything.
CURRENT="$("$TS" serve status --json 2>/dev/null | python3 -c '
import json, sys
d = json.load(sys.stdin) or {}
for hp, cfg in (d.get("Web") or {}).items():
    if hp.endswith(":443"):
        for h in (cfg.get("Handlers") or {}).values():
            print(h.get("Proxy", "")); break
' 2>/dev/null)"

if [ -z "$CURRENT" ]; then
  "$TS" serve --bg --https=443 "$PORT" >/dev/null || {
    echo "!! tailscale serve failed. On Linux only root or the operator may serve: once, run" >&2
    echo "   sudo tailscale set --operator=\$USER   and re-run this." >&2; exit 1; }
  echo "==> Serving http://127.0.0.1:$PORT on the tailnet"
elif [[ "$CURRENT" == *":$PORT" ]]; then
  echo "==> Already serving http://127.0.0.1:$PORT on the tailnet"
else
  echo "!! The tailnet's :443 already proxies to $CURRENT, not Conjure (:$PORT). Leaving it alone." >&2
  echo "   Free it with 'tailscale serve --https=443 off' if that's stale, then re-run." >&2
  exit 1
fi

echo "==> On the Quest (Tailscale app connected), open:"
echo "      https://$HOST/?user=<name>    (log in as <name>)"
echo "      https://$HOST/                (the default user)"
