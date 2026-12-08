#!/usr/bin/env bash
set -euo pipefail
key="$HOME/.ssh/maintenance"
known="$HOME/.ssh/known_hosts"
trap 'rm -f -- "$key" "$known"' EXIT
test "$#" -eq 0 || exit 2
test "${TASK:-}" = report || exit 2
[[ "${TENCENT_HOST:-}" =~ ^[A-Za-z0-9.-]+$ ]] || exit 2
[[ "${TENCENT_USER:-}" =~ ^[A-Za-z_][A-Za-z0-9_-]*$ ]] || exit 2
[[ "${HOST_FINGERPRINT:-}" =~ ^SHA256:[A-Za-z0-9+/=]+$ ]] || exit 2
[[ "${GITHUB_SHA:-}" =~ ^[a-f0-9]{40}$ ]] || exit 2
test -s "$key" || exit 2
test -s "$known" || exit 2
test "$(ssh-keygen -lf "$known" | awk '{print $2}')" = "$HOST_FINGERPRINT" || exit 2
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
script="$root/scripts/mcp-stall-report.py"
filter_hash=$(sha256sum "$script" 2>/dev/null) || exit 2
filter_sha256=${filter_hash%% *}
[[ "$filter_sha256" =~ ^[a-f0-9]{64}$ ]] || exit 2
printf 'report_source_sha=%s filter_sha256=%s\n' "$GITHUB_SHA" "$filter_sha256"
ssh -T -i "$key" -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
  -o "UserKnownHostsFile=$known" -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=3 \
  "$TENCENT_USER@$TENCENT_HOST" 'python3 -B -u -' < "$script"
