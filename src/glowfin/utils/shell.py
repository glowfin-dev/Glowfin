"""Quoting for the commands Glowfin suggests."""

from __future__ import annotations

import re
import shlex
import sys

_WINDOWS_PLAIN_RE = re.compile(r"[\w.:\\/@+=,-]+")


def shell_quote(text: str) -> str:
    """``text`` quoted for pasting into the user's shell: POSIX shells on Linux and macOS,
    Command Prompt and PowerShell on Windows (which both read double quotes, not single)."""
    if sys.platform != "win32":
        return shlex.quote(text)
    if _WINDOWS_PLAIN_RE.fullmatch(text):
        return text
    return '"' + text.replace('"', '""') + '"'
