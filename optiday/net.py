"""One place for TLS settings.

The python.org installer for macOS ships without trusted root certificates until you run its
"Install Certificates" script, so plain urllib/imaplib fail with CERTIFICATE_VERIFY_FAILED.
OptiDay never asks you to fix that: it uses the certifi bundle (a dependency) and falls back to
macOS's own bundle. Verification is never turned off.
"""
from __future__ import annotations

import os
import ssl
import urllib.request

_MAC_BUNDLE = "/etc/ssl/cert.pem"
_ctx: ssl.SSLContext | None = None


def _cafile() -> str | None:
    if os.environ.get("SSL_CERT_FILE"):
        return None  # the person chose a bundle; the default context already honours it
    try:
        import certifi
        path = certifi.where()
        if os.path.exists(path):
            return path
    except ImportError:
        pass
    paths = ssl.get_default_verify_paths()
    if (paths.cafile and os.path.exists(paths.cafile)) or (paths.capath and os.path.isdir(paths.capath)
                                                           and os.listdir(paths.capath)):
        return None
    return _MAC_BUNDLE if os.path.exists(_MAC_BUNDLE) else None


def ssl_context() -> ssl.SSLContext:
    """A verifying TLS context that works on a fresh python.org Python."""
    global _ctx
    if _ctx is None:
        _ctx = ssl.create_default_context(cafile=_cafile())
    return _ctx


def urlopen(req, timeout: float = 20):
    return urllib.request.urlopen(req, timeout=timeout, context=ssl_context())
