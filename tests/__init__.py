"""Test package marker for unittest discovery.

Having tests as a package ensures `python -m unittest` discovers and imports tests
recursively without requiring `unittest discover -s tests`, while registering
modular subdirectories (`services/`, `quant/`, `taishin/`) on `sys.path`.
"""

from __future__ import annotations

import os
from pathlib import Path
import socket
import sys

_ROOT = Path(__file__).resolve().parent.parent
for _sub in (_ROOT, _ROOT / "services", _ROOT / "quant", _ROOT / "taishin"):
    _p = str(_sub)
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _install_company_offline_network_guard() -> None:
    """Block outbound non-localhost socket/DNS calls on managed company machines."""
    userprofile = os.environ.get("USERPROFILE", "").strip().lower()
    if userprofile != r"c:\users\nexcore.be":
        return
    if getattr(socket.socket.connect, "_company_offline_guarded", False):
        return

    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_getaddrinfo = socket.getaddrinfo

    def _is_local_addr(addr: object) -> bool:
        if isinstance(addr, tuple) and addr:
            host = str(addr[0]).strip().lower()
            return host in ("127.0.0.1", "::1", "localhost", "")
        return False

    def _guard_connect(self, address):  # type: ignore[no-untyped-def]
        if not _is_local_addr(address):
            raise RuntimeError(f"BLOCKED_EXTERNAL_CONNECT: {address}")
        return orig_connect(self, address)

    def _guard_connect_ex(self, address):  # type: ignore[no-untyped-def]
        if not _is_local_addr(address):
            raise RuntimeError(f"BLOCKED_EXTERNAL_CONNECT_EX: {address}")
        return orig_connect_ex(self, address)

    def _guard_getaddrinfo(host, port, *args, **kwargs):  # type: ignore[no-untyped-def]
        host_norm = "" if host is None else str(host).strip().lower()
        if host_norm not in ("127.0.0.1", "::1", "localhost", ""):
            raise RuntimeError(f"BLOCKED_EXTERNAL_DNS: {host}:{port}")
        return orig_getaddrinfo(host, port, *args, **kwargs)

    _guard_connect._company_offline_guarded = True  # type: ignore[attr-defined]
    socket.socket.connect = _guard_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = _guard_connect_ex  # type: ignore[method-assign]
    socket.getaddrinfo = _guard_getaddrinfo  # type: ignore[assignment]


_install_company_offline_network_guard()
