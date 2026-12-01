"""TLS verification setting shared by every outbound HTTP client.

Uses the system / certifi CA store by default. Set CA_BUNDLE_PATH (or CA_CERT_PATH / REQUESTS_CA_BUNDLE) to a PEM
file only if you need a custom corporate or self-signed CA.
"""
import os


def ca_verify() -> str | bool:
    for var in ("CA_BUNDLE_PATH", "CA_CERT_PATH", "REQUESTS_CA_BUNDLE"):
        path = os.environ.get(var)
        if path and os.path.isfile(path):
            return path
    return True
