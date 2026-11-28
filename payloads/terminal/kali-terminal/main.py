"""Kali terminal payload.

The shell itself is a reviewed core capability; this payload just opens it.
All 46 keys work: letters, digits, Shift, Sym, Fn arrows/F-keys, Ctrl, Alt,
Enter, Backspace, Tab and Space. Esc returns to the payload menu.
"""
TITLE = "Kali Terminal"


def run(api) -> None:
    api.terminal()
