#!/usr/bin/env bash
set -Eeuo pipefail

version=${1:?usage: deploy-workbench-static.sh VERSION PACKAGE RELEASES_DIR ROOT SOURCE_COMMIT}
package=${2:?usage: deploy-workbench-static.sh VERSION PACKAGE RELEASES_DIR ROOT SOURCE_COMMIT}
releases_dir=${3:-/var/www/mino-workbench-releases}
root=${4:-/var/www/mino-workbench}
source_commit=${5:?expected full release source commit required}
validator="$(dirname "${BASH_SOURCE[0]}")/validate-workbench-release.py"
routing="$(dirname "${BASH_SOURCE[0]}")/install-workbench-routing.py"
asset_retention="$(dirname "${BASH_SOURCE[0]}")/retain-workbench-assets.py"
test -f "$validator" || { echo "Workbench release validator is missing: $validator" >&2; exit 1; }
for required in "$routing" "$(dirname "$routing")"/mino-{nexus,workbench}.conf; do
  test -r "$required" || { echo "Missing routing input: $required" >&2; exit 1; }
done
test -f "$asset_retention" || { echo "Workbench asset retention helper is missing: $asset_retention" >&2; exit 1; }

case "$version" in
  ''|*[!0-9A-Za-z.+-]*) echo "Invalid Workbench version: $version" >&2; exit 1 ;;
esac
for path in "$releases_dir" "$root"; do
  case "$path" in
    /|*/|*/../*|*/..|*/./*|*/.|*[!A-Za-z0-9._/-]*) echo "Unsafe Workbench path: $path" >&2; exit 1 ;;
    /*) ;;
    *) echo "Absolute Workbench paths required: $path" >&2; exit 1 ;;
  esac
done
package=$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$package")
test -f "$package" || { echo "Workbench package not found: $package" >&2; exit 1; }

stamp=$(date -u +%Y%m%dT%H%M%SZ)-$$
mkdir -p "$releases_dir"
exec 9>"$releases_dir/.deploy.lock"
flock -n 9 || { echo "Another Workbench deployment is active" >&2; exit 1; }
stage="$releases_dir/.stage-$version-$stamp-$$"
release="$releases_dir/$version"
previous_resolved=""
previous_target=""
previous_legacy=""
switched=0
pending="$root.next-$stamp"

cleanup() {
  status=$?
  trap - EXIT
  rm -f -- "$pending"
  if [ -d "$stage" ]; then rm -rf -- "$stage"; fi
  if [ "$status" -ne 0 ] && [ "$switched" -eq 1 ]; then
    echo "Workbench deployment failed; restoring previous root." >&2
    if [ -n "$previous_target" ]; then
      pending="$root.restore-$stamp"
      rm -f -- "$pending"
      ln -s "$previous_target" "$pending"
      mv -Tf -- "$pending" "$root"
    elif [ -n "$previous_legacy" ]; then
      if [ -d "$previous_legacy" ]; then
        rm -f -- "$root"
        mv -- "$previous_legacy" "$root"
      fi
    else
      rm -f -- "$root"
    fi
  fi
  exit "$status"
}
trap cleanup EXIT

mkdir -p "$stage"
python3 "$validator" package "$package" "$version" "$source_commit" "$stage"

if [ -e "$release" ] || [ -L "$release" ]; then
  test -d "$release" && test ! -L "$release" || { echo "Unsafe existing release: $release" >&2; exit 1; }
  python3 "$validator" directory "$release" "$version" "$source_commit"
  cmp -s "$stage/BUILD.json" "$release/BUILD.json" || { echo "Immutable Workbench release already exists with different metadata: $release" >&2; exit 1; }
else
  mv -- "$stage" "$release"
fi

if [ -L "$root" ]; then
  previous_target=$(readlink "$root")
  previous_resolved=$(readlink -f "$root")
  python3 "$asset_retention" "$root" "$root-compat"
elif [ -d "$root" ]; then
  python3 "$asset_retention" "$root" "$root-compat"
  previous_legacy="$releases_dir/.legacy-$stamp"
  switched=1
  mv -- "$root" "$previous_legacy"
elif [ -e "$root" ]; then
  echo "Unsafe existing Workbench root: $root" >&2
  exit 1
fi

pending="$root.next-$stamp"
rm -f -- "$pending"
ln -s "$release" "$pending"
switched=1
mv -Tf -- "$pending" "$root"

python3 "$routing" "$(dirname "$routing")" "$root"
switched=0
python3 "$asset_retention" --prune "$releases_dir" "$root" "${previous_resolved:-$previous_legacy}" || echo "Workbench release pruning failed; the verified release remains active" >&2
echo "Workbench $version deployed to $root -> $release"
