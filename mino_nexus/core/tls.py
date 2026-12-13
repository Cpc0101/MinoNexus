"""Verified TLS with a CA bundle fallback for Python installations on macOS."""
import os
import ssl


def ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if not os.environ.get("SSL_CERT_FILE") and not ctx.cert_store_stats().get("x509_ca"):
        for candidate in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
            if os.path.isfile(candidate):
                ctx.load_verify_locations(cafile=candidate)
                break
        else:
            try:
                import certifi  # type: ignore
                ctx.load_verify_locations(cafile=certifi.where())
            except ImportError:
                pass
    return ctx
