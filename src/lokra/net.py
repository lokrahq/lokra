"""TLS for Lokra's outbound HTTPS: Lokra Cloud, Slack and identity providers."""
from __future__ import annotations

import ssl
from functools import cache

import truststore


@cache
def tls_context() -> ssl.SSLContext:
    """Trust the certificates the operating system trusts, as a browser does. The standalone build carries
    its own Python, whose default certificate locations are those of the machine that built it."""
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
