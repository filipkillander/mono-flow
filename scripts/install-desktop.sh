#!/bin/bash
set -euo pipefail

usage() {
  echo "usage: $0 --expect-host HOST --expect-user USER --profile default|NAME --expect-revision SHA --expect-remote OWNER/REPO" >&2
  exit 2
}

expect_host=""
expect_user=""
profile=""
expect_revision=""
expect_remote=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --expect-host) expect_host="${2:-}"; shift 2 ;;
    --expect-user) expect_user="${2:-}"; shift 2 ;;
    --profile) profile="${2:-}"; shift 2 ;;
    --expect-revision) expect_revision="${2:-}"; shift 2 ;;
    --expect-remote) expect_remote="${2:-}"; shift 2 ;;
    *) usage ;;
  esac
done

[[ -n "$expect_host" && -n "$expect_user" && -n "$profile" && -n "$expect_revision" && -n "$expect_remote" ]] || usage
[[ "$(hostname)" == "$expect_host" ]] || { echo "refusing: host mismatch" >&2; exit 1; }
[[ "$(id -un)" == "$expect_user" ]] || { echo "refusing: user mismatch" >&2; exit 1; }

script_dir="$(cd "$(dirname "$0")" && pwd -P)"
repo_root="$(cd "$script_dir/.." && pwd -P)"
git_root="$(git -C "$repo_root" rev-parse --show-toplevel 2>/dev/null || true)"
[[ "$git_root" == "$repo_root" ]] || { echo "refusing: not the canonical Git root" >&2; exit 1; }
[[ "$(git -C "$repo_root" branch --show-current)" == "main" ]] || { echo "refusing: source branch is not main" >&2; exit 1; }
[[ -z "$(git -C "$repo_root" status --porcelain)" ]] || { echo "refusing: source tree is dirty" >&2; exit 1; }
[[ "$(git -C "$repo_root" rev-parse HEAD)" == "$expect_revision" ]] || { echo "refusing: source revision mismatch" >&2; exit 1; }
remote_url="$(git -C "$repo_root" remote get-url origin 2>/dev/null || true)"
case "$remote_url" in
  https://github.com/*) remote_identity="${remote_url#https://github.com/}" ;;
  git@github.com:*) remote_identity="${remote_url#git@github.com:}" ;;
  ssh://git@github.com/*) remote_identity="${remote_url#ssh://git@github.com/}" ;;
  *) echo "refusing: origin is not a supported GitHub remote" >&2; exit 1 ;;
esac
remote_identity="${remote_identity%.git}"
[[ "$remote_identity" == "$expect_remote" ]] || { echo "refusing: source remote mismatch" >&2; exit 1; }
[[ "$(git -C "$repo_root" rev-parse origin/main 2>/dev/null || true)" == "$expect_revision" ]] || { echo "refusing: source is not at origin/main" >&2; exit 1; }
remote_main="$(git -C "$repo_root" ls-remote origin refs/heads/main 2>/dev/null | awk 'NR == 1 {print $1}')"
[[ "$remote_main" == "$expect_revision" ]] || { echo "refusing: private remote main does not match source revision" >&2; exit 1; }

"$repo_root/scripts/verify.sh"

desktop_record="$HOME/Library/Application Support/Hermes/active-profile.json"
cli_record="$HOME/.hermes/active_profile"
desktop_profile=""
cli_profile=""
if [[ -f "$desktop_record" ]]; then
  desktop_profile="$(/usr/bin/plutil -extract profile raw "$desktop_record" 2>/dev/null || true)"
  [[ -n "$desktop_profile" ]] || { echo "refusing: cannot resolve active Desktop profile" >&2; exit 1; }
fi
if [[ -f "$cli_record" ]]; then
  cli_profile="$(tr -d '[:space:]' < "$cli_record")"
  [[ -n "$cli_profile" ]] || { echo "refusing: cannot resolve active Hermes profile" >&2; exit 1; }
fi
if [[ -n "$desktop_profile" && -n "$cli_profile" && "$desktop_profile" != "$cli_profile" ]]; then
  echo "refusing: active Desktop and Hermes profiles disagree" >&2
  exit 1
fi
active_profile="${desktop_profile:-${cli_profile:-default}}"
[[ "$profile" == "$active_profile" ]] || { echo "refusing: requested profile is not active" >&2; exit 1; }

if [[ "$profile" == "default" ]]; then
  target_home="$HOME/.hermes"
else
  target_home="$HOME/.hermes/profiles/$profile"
fi
[[ -f "$target_home/config.yaml" ]] || { echo "refusing: target HERMES_HOME has no config.yaml" >&2; exit 1; }

# Desktop resolves its plugins from the app-level root, one folder whichever
# profile is active: `desktop_plugins_root()` is `get_default_hermes_root() /
# "desktop-plugins"`. Writing under the profile instead leaves the plugin
# invisible until something reconciles it.
desktop_root="$HOME/.hermes/desktop-plugins"

source_file="$repo_root/desktop/plugin.js"
target_dir="$desktop_root/mono-flow"
target_file="$target_dir/plugin.js"
mkdir -p "$target_dir"

if [[ -f "$target_file" ]] && ! cmp -s "$source_file" "$target_file"; then
  cp -p "$target_file" "$target_file.previous"
fi

temp_file="$target_dir/.plugin.js.$$"
cp "$source_file" "$temp_file"
chmod 0644 "$temp_file"
mv "$temp_file" "$target_file"

cmp -s "$source_file" "$target_file" || { echo "refusing: installed file hash mismatch" >&2; exit 1; }
sha256="$(shasum -a 256 "$target_file" | awk '{print $1}')"
echo "installed mono-flow Desktop plugin: host=$expect_host user=$expect_user profile=$profile revision=$expect_revision sha256=$sha256"
