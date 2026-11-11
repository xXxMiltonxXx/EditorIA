"""Keep API secrets unreadable inside config.toml.

On Windows a secret is encrypted with DPAPI for the current Windows user
before it is written. A copied, backed-up, synced or leaked ``config.toml``
then holds no usable key, and another Windows account cannot decrypt it.

Other systems have no user-bound store without extra packages, so there the
value is kept as it is (protect the file with its permissions instead).
"""

from __future__ import annotations

import base64
import ctypes
import os

from loguru import logger

PREFIX = "dpapi:"
# Ties the encrypted value to this app: another program running as the same
# user cannot decrypt it by simply calling DPAPI without this entropy.
_ENTROPY = b"EditorIA/secret-store/v1"
_UI_FORBIDDEN = 0x1


def available() -> bool:
    return os.name == "nt"


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data: bytes) -> _Blob:
    buffer = ctypes.create_string_buffer(data, len(data))
    blob = _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    blob.buffer = buffer  # keep the memory alive as long as the blob
    return blob


def _dpapi(encrypt: bool, data: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    function = crypt32.CryptProtectData if encrypt else crypt32.CryptUnprotectData
    source, entropy, output = _blob(data), _blob(_ENTROPY), _Blob()
    if not function(ctypes.byref(source), None, ctypes.byref(entropy), None, None,
                    _UI_FORBIDDEN, ctypes.byref(output)):
        raise OSError("DPAPI could not process the value")
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(output.pbData, ctypes.c_void_p))


def is_protected(value: str) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def protect(value: str) -> str:
    """The value as it should be written to disk."""
    value = (value or "").strip()
    if not value or is_protected(value) or not available():
        return value
    try:
        return PREFIX + base64.b64encode(_dpapi(True, value.encode("utf-8"))).decode("ascii")
    except (OSError, ValueError, AttributeError) as exc:
        logger.warning(f"could not encrypt a secret, keeping it as is: {type(exc).__name__}")
        return value


def reveal(value: str) -> str:
    """The usable secret. "" when it was encrypted by another user or machine."""
    value = (value or "").strip()
    if not is_protected(value):
        return value
    if not available():
        return ""
    try:
        return _dpapi(False, base64.b64decode(value[len(PREFIX):])).decode("utf-8")
    except (OSError, ValueError, AttributeError):
        logger.warning("a saved secret cannot be read with this Windows account; enter it again")
        return ""


def mask(value: str) -> str:
    """A hint that identifies a key without showing it."""
    value = (value or "").strip()
    return f"••••{value[-4:]}" if len(value) >= 8 else "••••"
