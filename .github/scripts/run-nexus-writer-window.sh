#!/usr/bin/env bash
set -euo pipefail
[[ ${TENCENT_HOST:-} =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]] || exit 2
[[ ${TENCENT_USER:-} =~ ^[a-z_][a-z0-9_-]*$ ]] || exit 2
[[ ${HOST_FINGERPRINT:-} =~ ^SHA256:[A-Za-z0-9+/=]+$ ]] || exit 2
[[ ${GITHUB_SHA:-} =~ ^[0-9a-f]{40}$ ]] || exit 2
test -n "${DEPLOY_SSH_KEY:-}"
test -d "${RUNNER_TEMP:-}"
umask 077
transport=$(mktemp -d "$RUNNER_TEMP/nexus-writer-window.XXXXXX")
trap 'rm -rf -- "$transport"' EXIT
printf '%s\n' "$DEPLOY_SSH_KEY" > "$transport/key"
unset DEPLOY_SSH_KEY
ssh-keyscan -T 15 -t ed25519 "$TENCENT_HOST" > "$transport/known_hosts" 2>/dev/null
fingerprints=$(ssh-keygen -lf "$transport/known_hosts" | awk '{print $2}')
test "$fingerprints" = "$HOST_FINGERPRINT"
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
script="$root/scripts/nexus-writer-window.py"
script_sha=$(sha256sum "$script" | awk '{print $1}')
[[ $script_sha =~ ^[0-9a-f]{64}$ ]]
{
  printf 'CI_SOURCE_SHA = "%s"\nCI_SCRIPT_SHA256 = "%s"\n' "$GITHUB_SHA" "$script_sha"
  cat "$script"
} | ssh -i "$transport/key" -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes \
  -o "UserKnownHostsFile=$transport/known_hosts" -o ConnectTimeout=15 -o ConnectionAttempts=1 \
  "$TENCENT_USER@$TENCENT_HOST" 'python3 -B -'
