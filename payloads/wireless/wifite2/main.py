"""Run Kali's packaged wifite2 from the LCD terminal.

The package and every tool it invokes are installed by the DarkCard .deb, so
this payload only hands a command to the reviewed PTY shell. The command is
prefilled, never auto-executed: press Enter after OK.
"""
TITLE = "Wifite2"

COMMAND = "sudo wifite"


def run(api) -> None:
    api.screen(TITLE, [
        "Automated WPA/WPS/WEP audit",
        "Authorized networks only",
        f"Command: {COMMAND}",
        "OK  open shell",
        "ESC  back",
    ], "OK OPEN ENTER RUN ESC BACK")
    while True:
        key = api.read_key(0.15)
        if key in ("esc", "bs"):
            return
        if key in ("ok", "enter", "c", "l"):
            api.terminal(name="wifite2", prefill=COMMAND)
            return
