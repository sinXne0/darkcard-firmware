#!/usr/bin/env python3
"""Wired offensive assessment payload for the Cardputer Zero.

Every action is explicit and bounded. Only stdlib and tools already installed
in the Kali image are used (ip, nmap, arp-scan, tcpdump, nc). This payload is
for authorised penetration tests only.
"""

import csv
import datetime
import json
import os
import re
from pathlib import Path

TITLE = "Eth Offensive"
VERSION = "1.0.0"

DATA = Path(os.environ.get("HOME", "/home/kali")) / \
    ".local/share/darkcard/ethernet"
MENU = [
    "LAN SERVICE MAP", "CLEARTEXT WATCH", "ARP MAP", "BANNER GRAB",
    "DHCP OFFERS", "DRIFT REPORT",
]
IFACE_RE = re.compile(r"^[A-Za-z0-9_.:@-]+$")
IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


# -- helpers ---------------------------------------------------------------

def ensure_dir() -> None:
    try:
        DATA.mkdir(parents=True, exist_ok=True)
    except OSError:
        fallback = Path("/tmp/darkcard-ethernet")
        fallback.mkdir(parents=True, exist_ok=True)


def quote(value: object) -> str:
    return "'" + str(value).replace("'", "'\\''") + "'"


def shell(command: str, seconds: int = 30) -> str:
    """Run a bounded command and return its combined output."""
    try:
        return os.popen(f"timeout {seconds} {command} 2>&1").read()
    except OSError:
        return ""


def stamp() -> str:
    return datetime.datetime.now().strftime("%Y%m%dT%H%M%S")


def valid_ip(value: str) -> bool:
    if not IPV4_RE.match(value):
        return False
    return all(0 <= int(part) <= 255 for part in value.split("."))


def iface() -> str:
    out = shell("ip -br link show", 8)
    for line in out.splitlines():
        name = line.split()[0] if line.split() else ""
        if name.startswith(("eth", "en")) and IFACE_RE.match(name):
            return name
    return "eth0"


def subnet(name: str) -> str:
    if not IFACE_RE.match(name):
        return "192.168.1.0/24"
    out = shell(f"ip -4 route show dev {quote(name)}", 8)
    for line in out.splitlines():
        parts = line.split()
        if parts and re.match(r"^\d+\.\d+\.\d+\.\d+/\d+$", parts[0]):
            return parts[0]
    return "192.168.1.0/24"


def host_ip(line: str) -> str:
    tail = line.split("for ", 1)[-1].strip()
    if tail.endswith(")") and "(" in tail:
        tail = tail.rsplit("(", 1)[-1].rstrip(")")
    match = IPV4_RE.match(tail)
    return tail if match and valid_ip(tail) else ""


def parse_ports(output: str) -> list[tuple[str, str, str, str]]:
    rows: list[tuple[str, str, str, str]] = []
    host = ""
    for line in output.splitlines():
        if line.startswith("Nmap scan report for "):
            host = host_ip(line)
        elif "/tcp" in line and host:
            parts = line.split()
            if len(parts) >= 2 and parts[1] in ("open", "filtered"):
                port = parts[0].split("/")[0]
                service = parts[2] if len(parts) > 2 else ""
                rows.append((host, port, parts[1], service))
    return rows


def parse_arp(output: str) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    for line in output.splitlines():
        match = re.match(
            r"^([0-9a-fA-F:]{17})\s+(\d+\.\d+\.\d+\.\d+)\s*(.*)$",
            line.strip())
        if match and valid_ip(match.group(2)):
            rows.append((match.group(2), match.group(1),
                         match.group(3).strip()[:32]))
    return rows


def load_json(path: Path, default: object) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path: Path, value: object) -> None:
    ensure_dir()
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def say(api, lines: list[str], name: str = "") -> None:
    if name:
        ensure_dir()
        (DATA / name).write_text("\n".join(lines) + "\n", encoding="utf-8")
        lines = lines + [f"SAVED {name}"]
    api.message(lines[:7], 7)


def ask_ip(api) -> str:
    text = ""
    while True:
        api.screen("TARGET IP", [f"IP: {text or '_'}",
                                "TYPE 0-9 .  BS DEL",
                                "OK SCAN  ESC BACK"], "AUTHORISED TARGETS ONLY")
        key = api.read_key(0.15)
        if key in ("esc", "z", "h"):
            return ""
        if key == "bs":
            text = text[:-1]
        elif key == "ok":
            return text if valid_ip(text) else ""
        elif (key.isdigit() or key == ".") and len(text) < 15:
            text += key


# -- offensive actions -----------------------------------------------------

def lan_service_map(api) -> None:
    name = iface()
    net = subnet(name)
    out = shell(f"sudo -n nmap -sS -sV --top-ports 100 -T4 {quote(net)}", 150)
    rows = parse_ports(out)
    ensure_dir()
    path = DATA / "eth-lan-services.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["time", "host", "port", "state", "service"])
        for host, port, state, service in rows:
            writer.writerow([stamp(), host, port, state, service])
    hosts = sorted({row[0] for row in rows})
    say(api, [f"HOSTS {len(hosts)} PORTS {len(rows)}",
              f"NET {net}", f"FILE {path.name}"])


def cleartext_watch(api) -> None:
    name = iface()
    path = DATA / f"cleartext_{stamp()}.pcap"
    ensure_dir()
    flt = "tcp port 23 or tcp port 80 or udp port 161"
    shell(f"sudo -n tcpdump -i {quote(name)} -n -s 0 -w {quote(path)} "
          f"{quote(flt)}", 30)
    count = shell(f"tcpdump -nn -r {quote(path)} | wc -l", 15).strip()
    say(api, [f"CLEARTEXT {count} packets", f"FILE {path.name}",
              "TELNET HTTP SNMP"])


def arp_map(api) -> None:
    name = iface()
    out = shell(f"sudo -n arp-scan -l -I {quote(name)}", 45)
    rows = parse_arp(out)
    ensure_dir()
    path = DATA / "eth-arp-map.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["time", "ip", "mac", "vendor"])
        for ip, mac, vendor in rows:
            writer.writerow([stamp(), ip, mac, vendor])
    say(api, [f"DEVICES {len(rows)}", f"IFACE {name}", f"FILE {path.name}"])


def banner_grab(api) -> None:
    target = ask_ip(api)
    if not target:
        api.message(["NO VALID TARGET IP"], 4)
        return
    out = shell(f"sudo -n nmap -Pn --open --top-ports 50 {quote(target)}", 90)
    ports = re.findall(r"^(\d+)/tcp\s+open", out, re.MULTILINE)
    lines = [f"TARGET {target}", f"OPEN PORTS {len(ports)}"]
    for port in ports[:4]:
        banner = shell(f"printf '\\n' | nc -w 2 {quote(target)} {port}", 5)
        lines.append(f"{port}: {banner.strip()[:32] or 'no banner'}")
    say(api, lines, f"eth-banners_{target}.txt")


def dhcp_offers(api) -> None:
    name = iface()
    path = DATA / f"dhcp_{stamp()}.pcap"
    ensure_dir()
    shell(f"sudo -n tcpdump -i {quote(name)} -n -s 0 -w {quote(path)} "
          "'udp port 67 or udp port 68'", 30)
    count = shell(f"tcpdump -nn -r {quote(path)} | wc -l", 15).strip()
    say(api, [f"DHCP PACKETS {count}", f"FILE {path.name}",
              "PASSIVE CAPTURE"])


def drift_report(api) -> None:
    name = iface()
    net = subnet(name)
    out = shell(f"sudo -n nmap -sn {quote(net)}", 75)
    hosts = sorted({line for line in
                    (host_ip(item) for item in out.splitlines()
                     if item.startswith("Nmap scan report for ")) if line})
    path = DATA / "eth-hosts-baseline.json"
    previous = load_json(path, [])
    if not isinstance(previous, list) or not previous:
        save_json(path, hosts)
        say(api, [f"BASELINE {len(hosts)} HOSTS", f"NET {net}"])
        return
    new = [ip for ip in hosts if ip not in previous]
    gone = [ip for ip in previous if ip not in hosts]
    save_json(path, hosts)
    say(api, [f"NEW {len(new)}  GONE {len(gone)}",
              "NEW " + (", ".join(new[:3]) or "none")[:34],
              "GONE " + (", ".join(gone[:3]) or "none")[:34]],
        "eth-drift.txt")


ACTIONS = [lan_service_map, cleartext_watch, arp_map, banner_grab,
           dhcp_offers, drift_report]


def run(api) -> None:
    selected = 0
    while True:
        lines = [f"OFFENSIVE // {len(MENU)}"]
        for index, label in enumerate(MENU):
            lines.append(("> " if index == selected else "  ") + label)
        api.screen(TITLE, lines[:8], "FX MOVE OK RUN ESC BACK")
        key = api.read_key(0.15)
        if key in ("esc", "bs", "z", "h"):
            return
        if key in ("f", "k", "up"):
            selected = (selected - 1) % len(MENU)
        elif key in ("x", "j", "down"):
            selected = (selected + 1) % len(MENU)
        elif key == "ok":
            try:
                ACTIONS[selected](api)
            except OSError as exc:
                api.message([f"ERROR {str(exc)[:30]}"], 5)
