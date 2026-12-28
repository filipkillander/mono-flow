#!/usr/bin/env bash
# Install the loopback mobile mirror and its LaunchAgent.
# The Tailscale Serve route is a separate, explicit ingress change.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST="$HOME/.hermes/mono-flow/mobile"
PLIST="$HOME/Library/LaunchAgents/ai.hermes.mono-flow-mobile.plist"
LABEL="ai.hermes.mono-flow-mobile"
PORT="${MONO_FLOW_MOBILE_PORT:-8943}"

# The mirror serves the active profile's own store. Resolve the profile the
# same way the plugin does: an explicit MONO_FLOW_PROFILE, then Hermes'
# active_profile record, then the default profile.
PROFILE="${MONO_FLOW_PROFILE:-${HERMES_SESSION_PROFILE:-}}"
if [[ -z "$PROFILE" && -f "$HOME/.hermes/active_profile" ]]; then
  PROFILE="$(tr -d '[:space:]' < "$HOME/.hermes/active_profile")"
fi
if [[ -z "$PROFILE" || "$PROFILE" == "default" ]]; then
  PROFILE="default"
  PROFILE_HOME="$HOME/.hermes"
else
  PROFILE_HOME="$HOME/.hermes/profiles/$PROFILE"
fi
STORE_DIR="$PROFILE_HOME/mono-flow"

# Where mono_flow_core.py lives. MONO_FLOW_LIB wins; otherwise this checkout's
# own lib/ (the code being installed, so a new version is not shadowed by an
# older installed copy), then an installed copy (CLI install, default-profile
# plugin, any profile plugin).
resolve_lib() {
  local candidate
  for candidate in \
    "${MONO_FLOW_LIB:-}" \
    "$ROOT/lib" \
    "$HOME/.hermes/mono-flow/lib" \
    "$HOME/.hermes/plugins/mono-flow/lib" \
    "$HOME/.hermes/profiles/"*/plugins/mono-flow/lib; do
    if [[ -n "$candidate" && -f "$candidate/mono_flow_core.py" ]]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}

if ! LIB="$(resolve_lib)"; then
  echo "missing mono-flow core library (set MONO_FLOW_LIB to its lib directory)" >&2
  exit 1
fi

install -d -m 700 "$DEST" "$STORE_DIR"
install -m 644 "$ROOT/mobile/index.html" "$DEST/index.html"
install -m 644 "$ROOT/mobile/icon.svg" "$DEST/icon.svg"
install -m 644 "$ROOT/mobile/icon-32.png" "$DEST/icon-32.png"
install -m 644 "$ROOT/mobile/icon-180.png" "$DEST/icon-180.png"
install -m 644 "$ROOT/mobile/icon-192.png" "$DEST/icon-192.png"
install -m 644 "$ROOT/mobile/icon-512.png" "$DEST/icon-512.png"
install -m 644 "$ROOT/mobile/sw.js" "$DEST/sw.js"
install -m 644 "$ROOT/mobile/push.py" "$DEST/push.py"
install -m 644 "$ROOT/mobile/requirements.txt" "$DEST/requirements.txt"
install -m 755 "$ROOT/mobile/server.py" "$DEST/server.py"

# Web Push needs a Python with OpenSSL 1.1.1+ (the system 3.9 uses LibreSSL).
PYTHON_BIN="${MONO_FLOW_PYTHON:-}"
if [[ -z "$PYTHON_BIN" ]]; then
  for candidate in /usr/local/bin/python3 /opt/homebrew/bin/python3 /usr/bin/python3; do
    if [[ -x "$candidate" ]] && "$candidate" -c 'import sys, ssl; raise SystemExit(0 if sys.version_info >= (3, 10) and ssl.OPENSSL_VERSION_INFO >= (1, 1, 1) else 1)' 2>/dev/null; then
      PYTHON_BIN="$candidate"
      break
    fi
  done
fi
if [[ -z "$PYTHON_BIN" ]]; then
  echo "no suitable python3 (3.10+ with OpenSSL 1.1.1+) found" >&2
  exit 1
fi
TAG="$("$PYTHON_BIN" -c 'import sys; print(f"{sys.version_info.major}{sys.version_info.minor}")')"
VENV="$HOME/.hermes/mono-flow/venv-$TAG"
if [[ ! -x "$VENV/bin/python" ]]; then
  "$PYTHON_BIN" -m venv "$VENV"
fi
"$VENV/bin/python" -m pip install --quiet --upgrade pip
"$VENV/bin/python" -m pip install --quiet -r "$ROOT/mobile/requirements.txt"

# Generate VAPID once; the private key stays in the runtime directory (0600).
"$VENV/bin/python" - "$STORE_DIR" "$DEST" <<'PY'
import sys
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, sys.argv[2])
import push

if not push.ensure_vapid(root):
    raise SystemExit("could not generate VAPID keys")
print("VAPID keys ready")
PY

touch "$STORE_DIR/mobile.log"
chmod 600 "$STORE_DIR/mobile.log"

TOKEN_FILE="$STORE_DIR/mobile_token"
if [[ ! -s "$TOKEN_FILE" ]]; then
  /usr/bin/python3 -c 'import secrets; print(secrets.token_urlsafe(32))' >"$TOKEN_FILE"
  chmod 600 "$TOKEN_FILE"
fi

cat >"$PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$VENV/bin/python</string>
    <string>$DEST/server.py</string>
    <string>--port</string>
    <string>$PORT</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>MONO_FLOW_LIB</key><string>$LIB</string>
    <key>MONO_FLOW_MOBILE_PORT</key><string>$PORT</string>
    <key>HERMES_HOME</key><string>$PROFILE_HOME</string>
    <key>HERMES_SESSION_PROFILE</key><string>$PROFILE</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>WorkingDirectory</key><string>$DEST</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$STORE_DIR/mobile.log</string>
  <key>StandardErrorPath</key><string>$STORE_DIR/mobile.log</string>
</dict>
</plist>
PLIST_EOF

launchctl bootout "gui/$(id -u)" "$PLIST" >/dev/null 2>&1 || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
launchctl kickstart -k "gui/$(id -u)/$LABEL"

echo "installed $LABEL on 127.0.0.1:$PORT"
echo "token stored at $TOKEN_FILE"
echo "next: add the Tailscale Serve route, then open the link from the phone"
