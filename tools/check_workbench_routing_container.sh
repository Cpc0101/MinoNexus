#!/usr/bin/env bash
# Run inside an empty Linux container with nginx/http_v2, openssl, curl, bash, GNU mv and python3.
set -Eeuo pipefail
: "${WAVE2_DISPOSABLE_CONTAINER:?disposable fixture only}"
test -f /.dockerenv
test ! -e /var/www/mino-workbench
test ! -e /etc/nginx/mino-wave2
mkdir -p /etc/nginx/mino-wave2 /var/www/mino-workbench-releases /var/www/mino-workbench/assets
tmp=$(mktemp -d)
cp /templates/mino-{workbench,nexus}.conf "$tmp/"
cp /scripts/{install-workbench-routing.py,retain-workbench-assets.py,deploy-workbench-static.sh,validate-workbench-release.py} "$tmp/"
cert=/etc/letsencrypt/live/nexus.minocc.top
mkdir -p "$cert"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=workbench.minocc.top' \
  -addext 'subjectAltName=DNS:workbench.minocc.top,DNS:nexus.minocc.top' \
  -keyout "$cert/privkey.pem" -out "$cert/fullchain.pem" 2>/dev/null
export CURL_CA_BUNDLE="$cert/fullchain.pem"
# Exercise one active file containing both pre-migration vhosts, alongside an unrelated server.
cat /templates/mino-{workbench,nexus}.conf | sed -e 's/ ssl http2;/ ssl;/' \
  -e 's/listen 443 ssl;/listen 0.0.0.0:443 ssl;/g; s#location /assets/ {#location ^~ /assets/ {#' \
  -e '/location @workbench_previous_asset {/,/^[ ]*}/d' -e 's/try_files \$uri @workbench_previous_asset;/try_files $uri =404;/' \
  -e '/location \/scout-release\/ {/i\    location = /health { return 200 "fixture"; }' > /etc/nginx/mino-wave2/sites
cat >/etc/nginx/conf.d/default.conf <<'EOF'
include /etc/nginx/mino-wave2/sites;
server {
  listen 80;
  server_name unrelated.invalid;
  return 444;
}
EOF
cat >"$tmp/systemctl" <<'EOF'
#!/bin/sh
[ "$1" != show ] || { cat /var/run/nginx.pid; exit; }
[ "$*" = 'reload nginx' ] && exec nginx -s reload
EOF
chmod 755 "$tmp/systemctl"
export PATH="$tmp:$PATH"
printf 'old asset' > /var/www/mino-workbench/assets/prior-12345678.js
sha=$(printf '%040d' 1)
mkdir "$tmp/package"
printf 'new page' > "$tmp/package/index.html"
mkpackage() {
  python3 - "$tmp/package" "$1" "$sha" <<'PY'
from pathlib import Path
import hashlib,json,sys
root=Path(sys.argv[1])
(root/"BUILD.json").write_text(json.dumps(dict(version=sys.argv[2],source_commit=sys.argv[3],build_id=f"workbench-{sys.argv[2]}-{sys.argv[3]}",sha256={"index.html":hashlib.sha256((root/"index.html").read_bytes()).hexdigest()})))
PY
  tar -czf "$tmp/package.tgz" -C "$tmp/package" .
}
deploy() { bash "$tmp/deploy-workbench-static.sh" "$1" "$tmp/package.tgz" /var/www/mino-workbench-releases /var/www/mino-workbench "$sha"; }
nginx
mkpackage 1.2.3
# First fail the legacy directory migration, then verify both on-disk inputs are restored.
sed -i 's/return 200 "fixture"/return 503 "fixture"/' /etc/nginx/mino-wave2/sites
cp /etc/nginx/mino-wave2/sites "$tmp/old-sites"
if deploy 1.2.3; then exit 1; fi
test -d /var/www/mino-workbench && test ! -L /var/www/mino-workbench
grep -x 'old asset' /var/www/mino-workbench/assets/prior-12345678.js
cmp /etc/nginx/mino-wave2/sites "$tmp/old-sites"
sed -i 's/return 503 "fixture"/return 200 "fixture"/' /etc/nginx/mino-wave2/sites
deploy 1.2.3
curl --fail --http2 --silent --noproxy '*' --resolve workbench.minocc.top:443:127.0.0.1 https://workbench.minocc.top/assets/prior-12345678.js | grep -x 'old asset'
# Idempotent reinstall must leave unrelated vhosts and managed config byte-for-byte unchanged.
cp /etc/nginx/mino-wave2/sites "$tmp/installed"
deploy 1.2.3
cmp /etc/nginx/mino-wave2/sites "$tmp/installed"
# A broken TLS route must restore the old release pointer and the entire prior config.
sed -i 's/ ssl http2;/ ssl;/g; s/return 200 "fixture"/return 503 "fixture"/' /etc/nginx/mino-wave2/sites
cp /etc/nginx/mino-wave2/sites "$tmp/before-failed-switch"
mkpackage 1.2.4
if deploy 1.2.4; then exit 1; fi
cmp /etc/nginx/mino-wave2/sites "$tmp/before-failed-switch"
test "$(readlink -f /var/www/mino-workbench)" = /var/www/mino-workbench-releases/1.2.3
echo 'PASS: deploy from legacy combined vhosts; two HTTP/2 origins; compat body; no-op re-deploy; failed health check restores release and config'
