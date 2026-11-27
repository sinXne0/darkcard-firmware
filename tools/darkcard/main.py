#!/usr/bin/env python3
"""DarkCard tool entry point (one launcher entry per tool)."""

import sys

from apps import TOOLS
from ui import App


def main() -> int:
    name = sys.argv[1] if len(sys.argv) > 1 else ""
    tool = TOOLS.get(name)
    if tool is None:
        print("usage: main.py {wifi|bluetooth|ir|io|field|media}", file=sys.stderr)
        return 2
    app: App = tool()
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
