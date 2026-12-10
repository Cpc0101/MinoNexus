"""Check migration of a real-world legacy layout without an nginx service."""
from pathlib import Path
import runpy

root = Path(__file__).resolve().parents[1]
lib = runpy.run_path(str(root / "scripts/install-workbench-routing.py"))
wb, nx = lib["HOSTS"]
templates = {
    wb: "server { listen 443 ssl http2; location /assets/ { try_files $uri @workbench_previous_asset; } "
        "location @workbench_previous_asset { root /var/www/mino-workbench-compat; try_files $uri =404; } }",
    nx: "server { listen 443 ssl http2; location / { proxy_set_header X-Forwarded-For $remote_addr; } }",
}

def main():
    old = """
http {
  server { listen 0.0.0.0:443 ssl default_server; listen [::1]:443 ssl; listen 443 quic reuseport;
    server_name workbench.minocc.top  ; root /var/www/mino-workbench;
    location ^~ /assets/ { try_files $uri =404; add_header X-Tricky "semi; {#}"; }
  }
  server { listen *:443 ssl; server_name nexus.minocc.top;
    location / { proxy_pass http://backend; proxy_set_header Host $host;
        proxy_set_header x-forwarded-for $proxy_add_x_forwarded_for; }
  }
}
"""
    active = {"sites": old}
    changed = lib["render"](active, templates)["sites"]
    for s in ("listen 0.0.0.0:443 ssl default_server http2;", "listen [::1]:443 ssl http2;",
              "listen *:443 ssl http2;", "listen 443 quic reuseport;", "proxy_set_header Host $host;",
              "location ^~ /assets/ { try_files $uri @workbench_previous_asset;",
              'add_header X-Tricky "semi; {#}";', "proxy_set_header X-Forwarded-For $remote_addr;"):
        assert s in changed, s
    assert not lib["render"]({"sites": changed}, templates)
    modern = old.replace("listen *:443 ssl;", "listen *:443 ssl; http2 on;").replace(
        "proxy_set_header x-forwarded-for $proxy_add_x_forwarded_for;", "")
    assert "listen *:443 ssl; http2 on;" in lib["render"]({"sites": modern}, templates)["sites"]
    inherited = modern.replace("proxy_set_header Host $host;", "")
    for source in (inherited, old.replace("proxy_pass http://backend;", "include proxy.conf; proxy_pass http://backend;")):
        try:
            lib["render"]({"sites": source}, templates)
        except ValueError as exc:
            assert "inherited/included" in str(exc)
        else:
            raise AssertionError("migration would silently change upstream headers")
    print("PASS: address-bound dual-stack + quic; inline/header/asset migration; idempotence; inherited header refusal")

if __name__ == "__main__":
    main()
