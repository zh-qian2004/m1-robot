#!/usr/bin/env bash
set -euo pipefail
script_dir=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
activate="$script_dir/../activate-release.sh"
base=$(mktemp -d)
trap 'rm -rf "$base"' EXIT
release=edge-20261206-010203-abcdef0-1234abcd
mkdir -p "$base/runtime/node/bin" "$base/scripts" "$base/run" "$base/releases/$release/node_modules"
printf '#!/bin/sh\nexit 0\n' > "$base/runtime/node/bin/node"
cat > "$base/scripts/edge-service.sh" <<'SH'
#!/bin/sh
if [ "${FAIL_RELEASE:-}" = "$(cat "$M1_AUDIO_AGENT_BASE/run/active-release")" ] && [ "${1:-}" = start ]; then
  exit 1
fi
exit 0
SH
chmod +x "$base/runtime/node/bin/node" "$base/scripts/edge-service.sh"
touch "$base/releases/$release/release-manifest.json"
M1_AUDIO_AGENT_BASE="$base" bash "$activate" "$release"
test "$(cat "$base/run/active-release")" = "$release"
echo first-activation-ok
rm "$base/run/active-release"
if FAIL_RELEASE="$release" M1_AUDIO_AGENT_BASE="$base" bash "$activate" "$release"; then
  echo 'first activation failure unexpectedly succeeded' >&2
  exit 1
fi
test ! -f "$base/run/active-release"
echo first-activation-failure-cleanup-ok
old=edge-20261205-010203-abcdef0-1234abcd
printf '%s\n' "$old" > "$base/run/active-release"
if FAIL_RELEASE="$release" M1_AUDIO_AGENT_BASE="$base" bash "$activate" "$release"; then
  echo 'upgrade failure unexpectedly succeeded' >&2
  exit 1
fi
test "$(cat "$base/run/active-release")" = "$old"
echo upgrade-rollback-ok
