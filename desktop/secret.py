"""Keeps a password on this computer for "stay signed in": encrypted with Windows (DPAPI), so only the same
Windows user on the same computer can read it back. Not on Windows: nothing is kept (returns None)."""
from __future__ import annotations

import base64
import ctypes
import hashlib
import os
import sys
from ctypes import wintypes

from .settings import VERSION

_ENTROPY = b"KhataShop desktop stay-signed-in"


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data: bytes) -> _Blob:
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def _call(fn, data: bytes) -> bytes | None:
    src, ent, out = _blob(data), _blob(_ENTROPY), _Blob()
    if not fn(ctypes.byref(src), None, ctypes.byref(ent), None, None, 0x1, ctypes.byref(out)):  # 0x1: no UI
        return None
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def protect(text: str) -> str | None:
    if os.name != "nt":
        return None
    try:
        raw = _call(ctypes.windll.crypt32.CryptProtectData, text.encode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    return base64.b64encode(raw).decode("ascii") if raw else None


def unprotect(blob: str) -> str | None:
    if os.name != "nt" or not blob:
        return None
    try:
        raw = _call(ctypes.windll.crypt32.CryptUnprotectData, base64.b64decode(blob))
    except Exception:  # noqa: BLE001
        return None
    return raw.decode("utf-8") if raw is not None else None


def build_id() -> str:
    """Changes whenever KhataShop.exe is replaced by a new build: a saved sign-in is kept only for the
    build it was made with ("signed in until the app is updated")."""
    if getattr(sys, "frozen", False):
        try:
            st = os.stat(sys.executable)
            stamp = f"{st.st_size}:{int(st.st_mtime)}"
        except OSError:
            stamp = "?"
    else:
        stamp = "source"
    return VERSION + "-" + hashlib.sha256(stamp.encode()).hexdigest()[:16]
