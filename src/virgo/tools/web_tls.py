"""Reuse the parsed default certificate bundle across independent web clients."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def _bundle_context(pem: bytes):
    import ssl

    return ssl.create_default_context(cadata=pem.decode("ascii"))


def web_verify(*, trust_env: bool):
    import certifi

    # Let HTTPX handle user-selected trust stores and SSL key logging live.
    if os.environ.get("SSLKEYLOGFILE") or (
        trust_env and (os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"))
    ):
        return True
    # Key by the actual PEM. A replaced bundle may retain its size and mtime.
    pem = Path(certifi.where()).read_bytes()
    return _bundle_context(pem) if pem.isascii() else True
