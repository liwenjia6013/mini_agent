"""Output decoding shared by the foreground and background bash paths (and web tools)."""
from __future__ import annotations

import locale
import os

__all__ = ["decode_output", "oem_codepage"]


def oem_codepage() -> str | None:
    """The console (OEM) code page, which is not what locale.getpreferredencoding returns.

    Those are two different numbers on Windows: ANSI 1252 / OEM 437 in English, and both 936 on
    Chinese — which is why this broke silently for some users and not others. Under Python's
    UTF-8 mode getpreferredencoding reports utf-8 regardless, so the OEM page has to be asked for.
    """
    if os.name != "nt":
        return None
    try:
        import ctypes

        return f"cp{ctypes.windll.kernel32.GetOEMCP()}"
    except (ImportError, AttributeError, OSError):
        return None


def decode_output(raw: bytes, prefer_oem: bool = False) -> str:
    """Decode a command's merged output, trying the likely encoding first.

    The ordering is not cosmetic. GBK is *not* distinguishable from UTF-8 by validity alone:
    「目录」 in cp936 is `C4 BF C2 BC`, which is also a perfectly legal UTF-8 sequence and
    decodes to `Ŀ¼` without any error. So "try UTF-8, fall back on failure" silently produces
    mojibake for exactly the case this is meant to fix — a Chinese Windows `dir`.

    Which one to trust first therefore depends on who wrote the bytes:
      * cmd.exe builtins (`dir`, `ver`, its error messages) speak the OEM page;
      * bash, git, python, node and ripgrep all write UTF-8.
    The shell we picked decides, so callers pass `prefer_oem` for cmd.exe.
    """
    if not raw:
        return ""
    if raw.isascii():
        return raw.decode("ascii")  # identical under every candidate; skip the guessing
    oem = oem_codepage()
    preferred = [oem, "utf-8"] if prefer_oem else ["utf-8", oem]
    fallbacks = [locale.getpreferredencoding(False), "cp437", "latin-1"]
    for encoding in [*preferred, *fallbacks]:
        if not encoding:
            continue
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    # latin-1 decodes any byte, so this is unreachable in practice — but never raise from a tool
    return raw.decode("utf-8", "replace")
