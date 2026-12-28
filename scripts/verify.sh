#!/bin/bash
set -euo pipefail

script_dir="$(cd "$(dirname "$0")" && pwd -P)"
repo_root="$(cd "$script_dir/.." && pwd -P)"

node --check "$repo_root/desktop/plugin.js"
node --experimental-vm-modules "$repo_root/tests/test_desktop_plugin.mjs"
bash -n "$repo_root/scripts/install-desktop.sh"
bash -n "$repo_root/scripts/install-cli.sh"
bash -n "$repo_root/scripts/install-mobile.sh"
node --check "$repo_root/mobile/sw.js"
python3 -m py_compile "$repo_root/mobile/push.py" "$repo_root/mobile/server.py"
python3 -m py_compile "$repo_root/scripts/recover-card.py"
python3 "$repo_root/tests/test_mono_flow_core.py"
python3 "$repo_root/tests/test_card_image.py"
python3 "$repo_root/tests/test_push.py"
python3 "$repo_root/tests/test_deliver_ws.py"
python3 "$repo_root/tests/test_delivery_engine.py"
python3 "$repo_root/tests/test_plugin_api.py"
python3 "$repo_root/tests/test_mobile_server.py"
python3 "$repo_root/tests/test_mobile_render.py"
node --check "$repo_root/dashboard/plugin.js"
node "$repo_root/tests/test_dashboard_plugin.mjs"
python3 - "$repo_root" <<'PY'
import json
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
manifest = json.loads((root / "dashboard" / "manifest.json").read_text())
assert manifest["version"] == (root / "VERSION").read_text().strip()
PY

# CLI smoke on a throwaway store; never the live flow.
smoke="$(mktemp -d)"
trap 'rm -rf "$smoke"' EXIT
# The gate reads the profile's session ledger, so the smoke builds its own:
# one real session called `verify` for the default profile, and nothing else.
python3 - "$smoke/state.db" <<'PY'
import sqlite3
import sys
import time
from pathlib import Path

path = Path(sys.argv[1])
path.parent.mkdir(parents=True, exist_ok=True)
conn = sqlite3.connect(path)
conn.execute(
    "CREATE TABLE IF NOT EXISTS sessions ("
    "id TEXT PRIMARY KEY, source TEXT NOT NULL DEFAULT '',"
    "started_at REAL NOT NULL DEFAULT 0, ended_at REAL)"
)
conn.execute(
    "INSERT OR REPLACE INTO sessions(id, source, started_at) VALUES('verify','cli',?)",
    (time.time(),),
)
conn.commit()
conn.close()
PY
card_id="$(MONO_FLOW_ROOT="$smoke" HERMES_SESSION_PROFILE=default HERMES_SESSION_ID=verify \
  python3 "$repo_root/lib/mono_flow_cli.py" post \
    --question "Verify CLI?" --option "Yes" \
    --single-reason "Only one reasonable answer." \
    --context "CLI smoke against a temporary store; no real card is written to the flow." --json \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["created"] and d["card"]["id"].startswith("c"); print(d["card"]["id"])')"
MONO_FLOW_ROOT="$smoke" HERMES_SESSION_PROFILE=default python3 "$repo_root/lib/mono_flow_cli.py" audit --json \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["counts"]["open"] == 1'

# A truncated or unknown session id must be refused before any card exists.
refusal="$(mktemp)"
trap 'rm -rf "$smoke" "$refusal"' EXIT
if MONO_FLOW_ROOT="$smoke" HERMES_SESSION_PROFILE=default HERMES_SESSION_ID= \
  python3 "$repo_root/lib/mono_flow_cli.py" post \
    --question "Verify truncated id?" --option "Yes" \
    --single-reason "Only one reasonable answer." \
    --context "CLI smoke that must be refused: the session is not in the ledger." \
    --session veri --json >"$refusal" 2>&1; then
  echo "refusing: a truncated session_id was accepted" >&2
  exit 1
fi
grep -q "truncated" "$refusal" || { echo "refusing: the refusal does not name truncation" >&2; exit 1; }

# A card for another profile needs explicit consent, and the store is the
# active profile's own: the card above landed under $smoke/mono-flow/.
if MONO_FLOW_ROOT="$smoke" HERMES_SESSION_PROFILE=default HERMES_SESSION_ID=verify \
  python3 "$repo_root/lib/mono_flow_cli.py" post \
    --question "Verify cross profile?" --option "Yes" \
    --single-reason "Only one reasonable answer." \
    --context "CLI smoke that must be refused: another profile's card needs consent." \
    --profile other --json >"$refusal" 2>&1; then
  echo "refusing: a card for another profile was accepted without consent" >&2
  exit 1
fi
grep -q "consent" "$refusal" || { echo "refusing: the refusal does not name consent" >&2; exit 1; }

# The answered-but-undeliverable card has an explicit way out.
MONO_FLOW_ROOT="$smoke" HERMES_SESSION_PROFILE=default python3 "$repo_root/lib/mono_flow_cli.py" answer "$card_id" \
  --text "Run" --json >/dev/null
MONO_FLOW_ROOT="$smoke" HERMES_SESSION_PROFILE=default python3 "$repo_root/lib/mono_flow_cli.py" close "$card_id" \
  --reason "Verify the close path against a temporary store." --json \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["closed"] and d["status"] == "answered" and d["answer"] == "Run"'

echo "HDA plugin verification passed: mono-flow"
