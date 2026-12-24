#!/usr/bin/env python3
"""Validate TelePost's own TelePress pin without accessing another repository."""

from __future__ import annotations

import re
import sys
from pathlib import Path

REQUIREMENTS = Path(__file__).resolve().parent.parent / "requirements.txt"


def parse_requirements(text: str) -> str | None:
    entries = [line.strip() for line in text.splitlines()
               if re.match(r"^\s*telepress(?:\s|[\[=<>!~;]|$)", line, re.IGNORECASE)]
    if len(entries) != 1:
        return None
    match = re.fullmatch(r"telepress==([0-9]+\.[0-9]+\.[0-9]+)", entries[0])
    return match.group(1) if match else None


def main() -> int:
    version = parse_requirements(REQUIREMENTS.read_text(encoding="utf-8"))
    if not version:
        print("requirements.txt must contain exactly one telepress==X.Y.Z dependency", file=sys.stderr)
        return 1
    print(f"TelePost TelePress dependency is pinned to {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
