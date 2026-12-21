#!/bin/bash
set -euo pipefail

# Install the agent-facing mono-flow CLI next to the shared store.
# Idempotent, no network, no database write, no service restart.

script_dir="$(cd "$(dirname "$0")" && pwd -P)"
repo_root="$(cd "$script_dir/.." && pwd -P)"
target_root="${MONO_FLOW_ROOT:-$HOME/.hermes}/mono-flow"

for file in lib/mono_flow_core.py lib/mono_flow_cli.py lib/mono_flow_delivery.py \
            scripts/deliver_ws.py bin/mono-flow bin/mono-flow-delivery; do
  [[ -f "$repo_root/$file" ]] || { echo "refusing: missing $file" >&2; exit 1; }
done

mkdir -p "$target_root/lib" "$target_root/bin" "$target_root/scripts"
chmod 700 "$target_root" "$target_root/lib" "$target_root/bin" "$target_root/scripts"

install -m 600 "$repo_root/lib/mono_flow_core.py" "$target_root/lib/mono_flow_core.py"
install -m 600 "$repo_root/lib/mono_flow_cli.py" "$target_root/lib/mono_flow_cli.py"
install -m 600 "$repo_root/lib/mono_flow_delivery.py" "$target_root/lib/mono_flow_delivery.py"
install -m 600 "$repo_root/scripts/deliver_ws.py" "$target_root/scripts/deliver_ws.py"
install -m 700 "$repo_root/bin/mono-flow" "$target_root/bin/mono-flow"
install -m 700 "$repo_root/bin/mono-flow-delivery" "$target_root/bin/mono-flow-delivery"

cmp -s "$repo_root/lib/mono_flow_core.py" "$target_root/lib/mono_flow_core.py" || {
  echo "refusing: core hash mismatch" >&2; exit 1;
}
cmp -s "$repo_root/lib/mono_flow_cli.py" "$target_root/lib/mono_flow_cli.py" || {
  echo "refusing: CLI hash mismatch" >&2; exit 1;
}
cmp -s "$repo_root/lib/mono_flow_delivery.py" "$target_root/lib/mono_flow_delivery.py" || {
  echo "refusing: delivery engine hash mismatch" >&2; exit 1;
}
cmp -s "$repo_root/scripts/deliver_ws.py" "$target_root/scripts/deliver_ws.py" || {
  echo "refusing: delivery transport hash mismatch" >&2; exit 1;
}
cmp -s "$repo_root/bin/mono-flow" "$target_root/bin/mono-flow" || {
  echo "refusing: wrapper hash mismatch" >&2; exit 1;
}
cmp -s "$repo_root/bin/mono-flow-delivery" "$target_root/bin/mono-flow-delivery" || {
  echo "refusing: delivery wrapper hash mismatch" >&2; exit 1;
}

if ! printf '%s' ":$PATH:" | grep -q ":$target_root/bin:"; then
  echo "note: add $target_root/bin to PATH for the bare 'mono-flow' command" >&2
fi

echo "installed mono-flow CLI: $target_root/bin/mono-flow"
