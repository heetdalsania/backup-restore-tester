"""Terminal colour, used only on a real terminal and never when NO_COLOR is set (https://no-color.org)."""

from __future__ import annotations

import os
import sys

CODES = {"green": "32", "red": "31", "dim": "2", "bold": "1"}


def paint(text: str, style: str, colour: bool) -> str:
    if not colour or os.environ.get("NO_COLOR") or not sys.stdout.isatty():
        return text
    return f"\033[{CODES[style]}m{text}\033[0m"
