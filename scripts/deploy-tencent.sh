#!/usr/bin/env bash
set -Eeuo pipefail

version=${1:?usage: deploy-tencent.sh VERSION IMAGE_TAG DEPLOY_DIR}
image_tag=${2:?usage: deploy-tencent.sh VERSION IMAGE_TAG DEPLOY_DIR}
deploy_dir=${3:?usage: deploy-tencent.sh VERSION IMAGE_TAG DEPLOY_DIR}
case "$version" in
  ''|*[!0-9A-Za-z.+-]*) echo "Invalid version: $version" >&2; exit 1 ;;
esac
image_sha=${image_tag#"$version-"}
if [ "$image_tag" = latest ] || [[ "$image_tag" != "$version-"* ]] || ! [[ "$image_sha" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Invalid immutable image tag for version $version: $image_tag" >&2
  exit 1
fi
image="hkccr.ccs.tencentyun.com/mino/mino-nexus:$image_tag"
min_free_kb=${MINO_DEPLOY_MIN_FREE_KB:-3145728}
case "$min_free_kb" in
  ''|*[!0-9]*) echo "Invalid MINO_DEPLOY_MIN_FREE_KB: $min_free_kb" >&2; exit 1 ;;
esac
case "$deploy_dir" in
  /|*/|*[!A-Za-z0-9._/-]*) echo "Unsafe deploy directory: $deploy_dir" >&2; exit 1 ;;
esac

cd "$deploy_dir"
umask 077
exec 9> .deploy.lock
flock -n 9 || { echo "Another Nexus deployment is active" >&2; exit 1; }
stamp=$(date -u +%Y%m%dT%H%M%SZ)-$$
backup_dir="$deploy_dir/backups"
backup_file="$backup_dir/mino-data-$stamp.tar.gz"
previous_env=""
previous_compose=""
previous_version=""
previous_image_tag=""
previous_schema=""
previous_image=""
container=""
updated=0
trap 'test -n "${backup_file:-}" && [ -f "$backup_file" ] && echo "Data backup: $backup_file"' EXIT

available_kb() {
  df -Pk "$1" | awk 'NR == 2 { print $4 }'
}

require_free_space() {
  path=$1
  reason=$2
  available=$(available_kb "$path")
  case "$available" in
    ''|*[!0-9]*)
      echo "$reason: unable to read free disk space for $path" >&2
      return 1
      ;;
  esac
  if [ "$available" -lt "$min_free_kb" ]; then
    echo "$reason: free space is ${available} KiB, below required ${min_free_kb} KiB" >&2
    df -h "$path" >&2 || true
    return 1
  fi
}

require_deployment_free_space() {
  reason=$1
  require_free_space / "$reason"
  require_free_space "$deploy_dir" "$reason"
}

require_deployment_free_space "Deployment blocked: insufficient disk space"

if [ -f .env ]; then
  previous_env="$backup_dir/env-$stamp"
  mkdir -p "$backup_dir"
  cp .env "$previous_env"
  previous_version=$(sed -n 's/^MINO_NEXUS_VERSION=//p' .env | tail -n 1)
  previous_image_tag=$(sed -n 's/^MINO_NEXUS_IMAGE_TAG=//p' .env | tail -n 1)
fi
if [ -f docker-compose.yml ]; then
  mkdir -p "$backup_dir"
  previous_compose="$backup_dir/docker-compose-$stamp.yml"
  cp docker-compose.yml "$previous_compose"
fi

cp docker-compose.yml.next docker-compose.yml.next.validated
if [ -f .env ]; then
  cp .env .env.next
else
  : > .env.next
fi
if grep -q '^MINO_NEXUS_VERSION=' .env.next; then
  sed -i "s/^MINO_NEXUS_VERSION=.*/MINO_NEXUS_VERSION=$version/" .env.next
else
  printf 'MINO_NEXUS_VERSION=%s\n' "$version" >> .env.next
fi
if grep -q '^MINO_NEXUS_IMAGE_TAG=' .env.next; then
  sed -i "s/^MINO_NEXUS_IMAGE_TAG=.*/MINO_NEXUS_IMAGE_TAG=$image_tag/" .env.next
else
  printf 'MINO_NEXUS_IMAGE_TAG=%s\n' "$image_tag" >> .env.next
fi
# Production traffic reaches Nexus through the same-host HTTPS reverse proxy.
# Normalize legacy .env files so an old public bind cannot override the safe
# loopback-only default from docker-compose.yml.
if grep -q '^MINO_BIND_ADDRESS=' .env.next; then
  sed -i 's/^MINO_BIND_ADDRESS=.*/MINO_BIND_ADDRESS=127.0.0.1/' .env.next
else
  printf 'MINO_BIND_ADDRESS=127.0.0.1\n' >> .env.next
fi

set_public_env() {
  key=$1
  value=$2
  value=$(python3 - "$key" "$value" <<'PUBLIC_URL'
import ipaddress
import sys
from urllib.parse import urlsplit

key, raw = sys.argv[1:]
values = raw.split(',') if key == 'MINO_WORKBENCH_ORIGINS' else [raw]
normalized = []
for value in values:
    try:
        parts = urlsplit(value)
        port = parts.port
        host = parts.hostname or ''
        valid = (parts.scheme == 'https' and bool(host) and port in (None, 443)
                 and parts.username is None and parts.password is None
                 and not parts.query and not parts.fragment
                 and not any(c.isspace() or ord(c) < 32 for c in value))
        try:
            valid = valid and ipaddress.ip_address(host).is_global
        except ValueError:
            valid = valid and host != 'localhost' and not host.endswith('.localhost')
        if key != 'MINO_SCOUT_MANIFEST_URL':
            valid = valid and parts.path in ('', '/')
        if not valid:
            raise ValueError()
    except ValueError:
        raise SystemExit(f'{key} must use a public HTTPS URL on standard port 443')
    host = f'[{host}]' if ':' in host else host
    path = parts.path if key == 'MINO_SCOUT_MANIFEST_URL' else ''
    normalized.append(f'https://{host}{path}')
print(','.join(dict.fromkeys(normalized)))
PUBLIC_URL
  ) || return 1
  sed -i "/^${key}=/d" .env.next
  printf '%s=%s\n' "$key" "$value" >> .env.next
}

# A host-side nginx reaches the loopback-published container port through its bridge.
# Honor an explicit operator allow-list; never trust an entire subnet or arbitrary XFF.
proxy_ips=${MINO_PROXY_IPS:-}
if [ -z "$proxy_ips" ]; then
  proxy_ips=$(sed -n 's/^MINO_PROXY_IPS=//p' .env.next | tail -n 1)
  # Migrate the legacy wildcard to exact bridge peers rather than carrying it forward.
  case "$proxy_ips" in
    '*'|'"*"'|"'*'") proxy_ips="" ;;
  esac
fi
if [ -z "$proxy_ips" ]; then
  gateway=$(docker network inspect mino-production_default --format '{{range .IPAM.Config}}{{if .Gateway}}{{println .Gateway}}{{end}}{{end}}' 2>/dev/null | awk 'NF {print $1}' | paste -sd, - || true)
  test -n "$gateway" || { echo 'First deployment requires MINO_PROXY_IPS (exact host proxy peer addresses)' >&2; exit 1; }
  proxy_ips="127.0.0.1,$gateway"
fi
proxy_ips=$(python3 - "$proxy_ips" <<'PEERS'
import ipaddress, sys
peers = [ipaddress.ip_address(text.strip()) for text in sys.argv[1].split(",")]
if any(p.is_unspecified or p.is_multicast or getattr(p, "scope_id", None) for p in peers):
    raise SystemExit("Invalid proxy peer address")
print(",".join(dict.fromkeys(map(str, peers))))
PEERS
)
# Compose prefers the shell variable over .env; use the same normalized value in both.
export MINO_PROXY_IPS="$proxy_ips"
sed -i '/^MINO_PROXY_IPS=/d' .env.next
printf 'MINO_PROXY_IPS=%s\n' "$proxy_ips" >> .env.next

set_public_env MINO_NEXUS_PUBLIC_URL "${MINO_NEXUS_PUBLIC_URL:-https://nexus.minocc.top}"
set_public_env MINO_WORKBENCH_PUBLIC_URL "${MINO_WORKBENCH_PUBLIC_URL:-https://workbench.minocc.top}"
set_public_env MINO_SCOUT_MANIFEST_URL "${MINO_SCOUT_MANIFEST_URL:-https://nexus.minocc.top/scout-release/manifest.json}"
set_public_env MINO_WORKBENCH_ORIGINS "${MINO_WORKBENCH_ORIGINS:-https://workbench.minocc.top}"

credential_key_file=${MINO_NEXUS_CREDENTIAL_MASTER_KEY_FILE:-$deploy_dir/.secrets/credential-master.key}
case "$credential_key_file" in
  /*) ;;
  *) echo "MINO_NEXUS_CREDENTIAL_MASTER_KEY_FILE must be an absolute path" >&2; exit 1 ;;
 esac
case "$credential_key_file" in
  *[[:space:]]*|*[\"\']*) echo "Unsafe credential key file path" >&2; exit 1 ;;
esac
if [ ! -r "$credential_key_file" ]; then
  echo "Credential key file is missing or unreadable: $credential_key_file" >&2
  exit 1
fi
sed -i '/^MINO_NEXUS_CREDENTIAL_MASTER_KEY_FILE=/d' .env.next
printf 'MINO_NEXUS_CREDENTIAL_MASTER_KEY_FILE=%s\n' "$credential_key_file" >> .env.next

s3_env_file=${MINO_S3_ENV_FILE:-$deploy_dir/.secrets/cos-artifacts.env}
case "$s3_env_file" in
  /*) ;;
  *) echo "MINO_S3_ENV_FILE must be an absolute path" >&2; exit 1 ;;
esac
case "$s3_env_file" in
  *[[:space:]]*|*[\"\']*) echo "Unsafe S3 env file path" >&2; exit 1 ;;
esac
if [ ! -e "$s3_env_file" ]; then
  mkdir -p "$(dirname "$s3_env_file")"
  umask 077
  : > "$s3_env_file"
fi
sed -i '/^MINO_S3_ENV_FILE=/d' .env.next
printf 'MINO_S3_ENV_FILE=%s\n' "$s3_env_file" >> .env.next

fabric_env_file=${CCG_FABRIC_ENV_FILE:-$deploy_dir/.secrets/ccg-fabric.env}
case "$fabric_env_file" in
  /*) ;;
  *) echo "CCG_FABRIC_ENV_FILE must be an absolute path" >&2; exit 1 ;;
esac
case "$fabric_env_file" in
  *[[:space:]]*|*[\"\']*) echo "Unsafe Fabric env file path" >&2; exit 1 ;;
esac
if [ ! -e "$fabric_env_file" ]; then
  mkdir -p "$(dirname "$fabric_env_file")"
  umask 077
  : > "$fabric_env_file"
fi
sed -i '/^CCG_FABRIC_ENV_FILE=/d' .env.next
printf 'CCG_FABRIC_ENV_FILE=%s\n' "$fabric_env_file" >> .env.next

MINO_NEXUS_IMAGE_TAG="$image_tag" docker compose --env-file .env.next -f docker-compose.yml.next.validated config > /dev/null
if [ "${MINO_DEPLOY_SKIP_PULL:-0}" = "1" ]; then
  require_deployment_free_space "Deployment blocked before image check: insufficient disk space"
  docker image inspect "$image" > /dev/null
else
  require_deployment_free_space "Deployment blocked before image pull: insufficient disk space"
  MINO_NEXUS_IMAGE_TAG="$image_tag" docker compose --env-file .env.next -f docker-compose.yml.next.validated pull nexus
fi

capture_failure_diagnostics() {
  echo "Collecting Nexus deployment diagnostics." >&2
  df -h >&2 || true
  df -i >&2 || true
  docker system df >&2 || true
  docker compose ps -a >&2 || true
  docker compose logs --no-color --tail 200 nexus >&2 || true
  failed_container=$(docker compose ps -aq nexus 2>/dev/null | head -n 1 || true)
  if [ -n "$failed_container" ]; then
    docker inspect --format 'image={{.Config.Image}}' "$failed_container" >&2 || true
    docker inspect --format 'healthcheck={{json .Config.Healthcheck}}' "$failed_container" >&2 || true
    docker inspect --format 'state={{json .State}}' "$failed_container" >&2 || true
  fi
  echo "Direct loopback health probe:" >&2
  curl --silent --show-error --max-time 5 http://127.0.0.1:50104/health >&2 || true
  echo >&2
}

wait_for_nexus() {
  timeout_seconds=${1:-180}
  deadline=$((SECONDS + timeout_seconds))
  restarting_count=0
  while [ "$SECONDS" -lt "$deadline" ]; do
    current_container=$(docker compose ps -q nexus 2>/dev/null | head -n 1 || true)
    if [ -n "$current_container" ]; then
      state=$(docker inspect --format '{{.State.Status}}' "$current_container" 2>/dev/null || true)
      case "$state" in
        exited|dead) return 1 ;;
        restarting)
          restarting_count=$((restarting_count + 1))
          if [ "$restarting_count" -ge 3 ]; then
            echo "Nexus container is restarting repeatedly; treating deployment as failed." >&2
            return 1
          fi
          ;;
        *) restarting_count=0 ;;
      esac
      if curl --fail --silent --max-time 5 http://127.0.0.1:50104/health > /dev/null; then
        return 0
      fi
    fi
    sleep 3
  done
  return 1
}

data_schema() {
  docker run --rm --volumes-from "$1:ro" --entrypoint python "$2" -c '
import shutil, sqlite3, tempfile
from pathlib import Path
path = Path("/data/mino.db")
if not path.is_file():
    raise SystemExit("Production database is missing")
# The writer is stopped before copying. SQLite may need writable shared-memory
# files even for a reader; recovery is confined to the disposable copy.
with tempfile.TemporaryDirectory(prefix="mino-schema-probe-") as root:
    target = Path(root) / path.name
    for suffix in ("", "-wal", "-shm"):
        source = Path(str(path) + suffix)
        if source.is_file():
            shutil.copyfile(source, str(target) + suffix)
    with sqlite3.connect(target) as db:
        assert db.execute("PRAGMA quick_check").fetchall() == [("ok",)], "Database integrity check failed"
        print(db.execute("PRAGMA user_version").fetchone()[0])
'
}

rollback() {
  status=$?
  trap - ERR
  set +e
  capture_failure_diagnostics
  # A migrated volume must not be restarted with an older schema contract.
  current_container=$(docker compose ps -aq nexus 2>/dev/null | head -n 1)
  if [ "$updated" -eq 1 ]; then
    if [ -z "$current_container" ]; then
      echo "Automatic rollback refused: upgraded data state is unknown; configuration and backups retained." >&2
      exit "$status"
    fi
    docker compose stop nexus
    current_schema=$(data_schema "$current_container" "$previous_image")
    if [ -z "$current_schema" ] || [ -z "$previous_schema" ] || [ "$current_schema" != "$previous_schema" ]; then
      echo "Automatic rollback refused: schema ${previous_schema:-unknown} -> ${current_schema:-unknown}." >&2
      failed_backup="$backup_dir/mino-data-failed-$stamp.tar.gz"
      if docker run --rm --volumes-from "$current_container:ro" --entrypoint tar "$previous_image" \
        -czf - -C /data . > "$failed_backup.partial" && gzip -t "$failed_backup.partial" && mv "$failed_backup.partial" "$failed_backup"; then
        echo "Post-failure data backup: $failed_backup" >&2
      else
        echo "Post-failure backup did not complete; original data volume and partial archive are retained." >&2
      fi
      echo "Nexus is stopped; upgraded data and new configuration are retained." >&2
      echo "Pre-upgrade data: $backup_file" >&2
      echo "Restore the matching database and documents only after reviewing post-upgrade writes." >&2
      exit "$status"
    fi
  fi
  echo "Deployment failed; attempting schema-compatible rollback." >&2
  if [ -n "$previous_compose" ] && [ -f "$previous_compose" ]; then cp "$previous_compose" docker-compose.yml; fi
  if [ -n "$previous_env" ] && [ -f "$previous_env" ]; then cp "$previous_env" .env; fi
  if [ -n "$previous_image_tag" ]; then
    MINO_NEXUS_IMAGE_TAG="$previous_image_tag" docker compose up -d --no-build --pull never
    if wait_for_nexus 180; then
      echo "Rollback healthy with immutable image tag $previous_image_tag." >&2
    else
      echo "Rollback FAILED with immutable image tag $previous_image_tag." >&2
      capture_failure_diagnostics
      exit 1
    fi
  elif [ -n "$previous_version" ]; then
    MINO_NEXUS_VERSION="$previous_version" docker compose up -d --no-build --pull never
    if wait_for_nexus 180; then
      echo "Rollback healthy with legacy version $previous_version." >&2
    else
      echo "Rollback FAILED with legacy version $previous_version." >&2
      capture_failure_diagnostics
      exit 1
    fi
  fi
  exit "$status"
}
trap rollback ERR

downtime_started=""
if [ -f docker-compose.yml ]; then
  container=$(docker compose ps -aq nexus 2>/dev/null | head -n 1 || true)
fi
if [ -n "$container" ]; then
  previous_image=$(docker inspect -f '{{.Config.Image}}' "$container")
  was_running=$(docker inspect -f '{{.State.Running}}' "$container" 2>/dev/null || echo "false")
  volume_name=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' "$container")
  test -n "$volume_name" || { echo "Named production data volume required for backup" >&2; false; }
  writers=$(docker ps --no-trunc -q --filter "volume=$volume_name")
  if [ "$was_running" = "true" ]; then
    test "$writers" = "$container" || { echo "Production data volume has unexpected running containers; refusing upgrade" >&2; false; }
  else
    test -z "$writers" || { echo "Production data volume has unexpected running containers while Nexus is stopped; refusing upgrade" >&2; false; }
  fi
  require_deployment_free_space "Deployment blocked before stopping Nexus: insufficient disk space"
  if [ "$was_running" = "true" ]; then
    downtime_started=$(date +%s)
    docker compose stop nexus
  fi
  previous_schema=$(data_schema "$container" "$previous_image")
  if docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' "$container" | grep -q .; then
    mkdir -p "$backup_dir"
    if ! require_deployment_free_space "backup failed: insufficient disk space"; then
      rm -f -- "$backup_file.partial"
      false
    fi
    if ! docker run --rm --volumes-from "$container:ro" --entrypoint tar "$(docker inspect -f '{{.Config.Image}}' "$container")" \
      -czf - -C /data . > "$backup_file.partial"; then
      echo "backup failed: data archive command failed" >&2
      rm -f -- "$backup_file.partial"
      false
    fi
    if [ ! -s "$backup_file.partial" ]; then
      echo "backup failed: data archive is empty" >&2
      rm -f -- "$backup_file.partial"
      false
    fi
    if ! gzip -t "$backup_file.partial"; then
      echo "backup failed: data archive failed gzip validation" >&2
      rm -f -- "$backup_file.partial"
      false
    fi
    if ! mv -- "$backup_file.partial" "$backup_file"; then
      echo "backup failed: unable to finalize data archive" >&2
      rm -f -- "$backup_file.partial"
      false
    fi
    printf 'previous_image=%s\nprevious_schema=%s\nnext_image=%s\n' "$previous_image" "$previous_schema" "$image" > "$backup_dir/release-$stamp.txt"
  fi
else
  mkdir -p "$backup_dir"
fi

mv docker-compose.yml.next.validated docker-compose.yml
mv .env.next .env
updated=1

MINO_NEXUS_IMAGE_TAG="$image_tag" docker compose up -d --no-build --pull never
wait_for_nexus 180
test "$(docker compose ps -q nexus | xargs -r docker inspect --format '{{.Config.Image}}')" = "$image"
health=$(curl --fail --silent --show-error --retry 10 --retry-delay 3 --max-time 10 http://127.0.0.1:50104/health)
printf '%s' "$health" | grep -Fq "\"nexus_version\":\"$version\""
test "$(docker compose ps --status running --services | grep -c '^nexus$')" -eq 1
port_mapping=$(docker compose port nexus 50104 2>/dev/null | head -n 1)
test "$port_mapping" = "127.0.0.1:50104" || {
  echo "Refusing deployment: Nexus port mapping is '$port_mapping', expected 127.0.0.1:50104" >&2
  false
}
test "$(docker compose exec -T nexus printenv FORWARDED_ALLOW_IPS)" = "$proxy_ips" || {
  echo "Nexus runtime proxy peers do not match the normalized deployment allow-list" >&2
  false
}
updated=0
trap - ERR
if [ -n "$downtime_started" ]; then
  echo "Nexus upgrade downtime: $(( $(date +%s) - downtime_started ))s"
fi

prune_old_nexus_images() {
  repository="hkccr.ccs.tencentyun.com/mino/mino-nexus"
  keep_previous_tag=""
  if [ -n "$previous_image_tag" ]; then
    keep_previous_tag="$repository:$previous_image_tag"
  fi
  images=$(docker image ls --format '{{.Repository}}:{{.Tag}}' "$repository") || {
    echo "Warning: unable to list old Nexus images for cleanup." >&2
    return 0
  }
  while IFS= read -r candidate; do
    case "$candidate" in
      ''|"$image"|"$previous_image"|"$keep_previous_tag"|"$repository:latest"|*'<none>') continue ;;
    esac
    docker image rm "$candidate" >/dev/null 2>&1 || true
  done <<< "$images"
}

# Keep the current and previous release for rollback, but remove older immutable
# tags that the generic image prune leaves behind and eventually fill the disk.
prune_old_nexus_images
docker image prune -f --filter 'until=168h' >/dev/null 2>&1 || true
docker builder prune -f >/dev/null 2>&1 || true
echo "Deployed Nexus $version using $image_tag to $deploy_dir"
