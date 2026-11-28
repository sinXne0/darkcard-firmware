#!/usr/bin/env python3
"""Wired defensive audit payload for the Cardputer Zero.

All checks are passive or read-only. Only stdlib and tools already installed
in the Kali image are used (ip, nmap, arp-scan, tcpdump, ethtool, ping).
"""

import csv
import datetime
import json
import os
import re
from pathlib import Path

TITLE = "Eth Defensive"
VERSION = "1.0.0"

DATA = Path(os.environ.get("HOME", "/home/kali")) / \
    ".local/share/darkcard/ethernet"
MENU = [
    "ROGUE DHCP", "ARP WATCH", "CLEARTEXT HYGIENE", "SERVICE AUDIT",
    "LINK HEALTH", "LOSS BASELINE",
]
RISK_PORTS = {21, 23, 80, 445, 1433, 3306, 3389, 8080, 9100}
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
        parts = line.split()
        name = parts[0] if parts else ""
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


def gateway() -> str:
    out = shell("ip route show default", 8)
    match = re.search(r"default via (\d+\.\d+\.\d+\.\d+)", out)
    return match.group(1) if match and valid_ip(match.group(1)) else ""


def host_ip(line: str) -> str:
    tail = line.split("for ", 1)[-1].strip()
    if tail.endswith(")") and "(" in tail:
        tail = tail.rsplit("(", 1)[-1].rstrip(")")
    return tail if valid_ip(tail) else ""


def parse_ports(output: str) -> list[tuple[str, str, str, str]]:
    rows: list[tuple[str, str, str, str]] = []
    host = ""
    for line in output.splitlines():
        if line.startswith("Nmap scan report for "):
            host = host_ip(line)
        elif "/tcp" in line and host:
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "open":
                rows.append((host, parts[0].split("/")[0], parts[1],
                             parts[2] if len(parts) > 2 else ""))
    return rows


def parse_arp(output: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in output.splitlines():
        match = re.match(
            r"^([0-9a-fA-F:]{17})\s+(\d+\.\d+\.\d+\.\d+)", line.strip())
        if match and valid_ip(match.group(2)):
            found[match.group(2)] = match.group(1).lower()
    return found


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


# -- defensive actions -----------------------------------------------------

def rogue_dhcp(api) -> None:
    name = iface()
    path = DATA / f"dhcp_audit_{stamp()}.pcap"
    ensure_dir()
    shell(f"sudo -n tcpdump -i {quote(name)} -n -s 0 -w {quote(path)} "
          "'udp port 67 or udp port 68'", 30)
    out = shell(f"tcpdump -nn -vv -r {quote(path)}", 20)
    servers = sorted({ip for ip in
                      re.findall(r"Server-ID\s+(\d+\.\d+\.\d+\.\d+)", out)
                      if valid_ip(ip)})
    baseline_path = DATA / "eth-dhcp-servers.json"
    previous = load_json(baseline_path, [])
    if not isinstance(previous, list) or not previous:
        save_json(baseline_path, servers)
        say(api, [f"BASELINE {len(servers)} SERVERS",
                  ", ".join(servers[:3]) or "none", "PASSIVE CAPTURE"])
        return
    new = [ip for ip in servers if ip not in previous]
    save_json(baseline_path, sorted(set(previous) | set(servers)))
    say(api, [f"SERVERS {len(servers)}  NEW {len(new)}",
              "NEW " + (", ".join(new[:3]) or "none")[:34]],
        "eth-dhcp-watch.txt")


def arp_watch(api) -> None:
    name = iface()
    out = shell(f"sudo -n arp-scan -l -I {quote(name)}", 45)
    current = parse_arp(out)
    path = DATA / "eth-arp-baseline.json"
    previous = load_json(path, {})
    if not isinstance(previous, dict) or not previous:
        save_json(path, current)
        say(api, [f"BASELINE {len(current)} DEVICES", f"IFACE {name}"])
        return
    new = sorted(ip for ip in current if ip not in previous)
    changed = sorted(ip for ip in current
                     if ip in previous and previous[ip] != current[ip])
    gone = sorted(ip for ip in previous if ip not in current)
    save_json(path, current)
    say(api, [f"DEVICES {len(current)}  NEW {len(new)}  CHANGED {len(changed)}",
              "NEW " + (", ".join(new[:2]) or "none")[:38],
              "CHANGED " + (", ".join(changed[:2]) or "none")[:38],
              "GONE " + str(len(gone))], "eth-arp-watch.txt")


def cleartext_hygiene(api) -> None:
    captures = sorted(DATA.glob("cleartext_*.pcap"),
                      key=lambda item: item.stat().st_mtime, reverse=True)
    if captures:
        source = captures[0]
    else:
        source = DATA / f"hygiene_{stamp()}.pcap"
        ensure_dir()
        shell(f"sudo -n tcpdump -i {quote(iface())} -n -s 0 -w {quote(source)} "
              "'tcp port 23 or tcp port 80 or udp port 161'", 25)
    out = shell(f"tcpdump -nn -r {quote(source)}", 20)
    ports = [int(port) for port in re.findall(r"\.(\d+):", out)]
    lines = [f"CAPTURE {source.name}",
             f"HTTP {ports.count(80)}  TELNET {ports.count(23)}",
             f"SNMP {ports.count(161)}  TOTAL {len(ports)}"]
    say(api, lines, "eth-cleartext-hygiene.txt")


def service_audit(api) -> None:
    name = iface()
    net = subnet(name)
    out = shell(f"sudo -n nmap -sS --top-ports 100 -T4 {quote(net)}", 150)
    rows = parse_ports(out)
    risky = [row for row in rows if int(row[1]) in RISK_PORTS]
    ensure_dir()
    path = DATA / "eth-service-audit.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["time", "host", "port", "state", "service"])
        for row in rows:
            writer.writerow([stamp()] + list(row))
    say(api, [f"RISKY {len(risky)} OF {len(rows)} OPEN",
              ", ".join(f"{row[0]}:{row[1]}" for row in risky[:2])[:38],
              f"FILE {path.name}"])


def link_health(api) -> None:
    name = iface()
    info = shell(f"sudo -n ethtool {quote(name)}", 10)
    stats = shell(f"sudo -n ethtool -S {quote(name)}", 10)

    def field(label: str) -> str:
        for line in info.splitlines():
            if label in line and ":" in line:
                return line.split(":", 1)[1].strip()
        return "?"

    bad: list[tuple[str, int]] = []
    for line in stats.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        if re.search(r"error|drop|miss|fail|over|under|crc", key, re.I):
            try:
                count = int(value.strip())
            except ValueError:
                continue
            if count > 0:
                bad.append((key.strip(), count))
    bad.sort(key=lambda item: item[1], reverse=True)
    lines = [f"{name} {field('Speed:')} {field('Duplex:')}",
             f"NONZERO ERROR COUNTERS {len(bad)}"]
    lines.extend(f"{key[:24]} {count}" for key, count in bad[:3])
    say(api, lines, f"eth-link-health_{stamp()}.txt")


def loss_baseline(api) -> None:
    target = gateway()
    if not target:
        api.message(["NO DEFAULT GATEWAY", "CHECK LINK STATUS"], 5)
        return
    out = shell(f"ping -c 10 {quote(target)}", 20)
    loss_match = re.search(r"(\d+)% packet loss", out)
    avg_match = re.search(r"rtt min/avg/max/mdev = [\d.]+/([\d.]+)/", out)
    loss = loss_match.group(1) if loss_match else "?"
    avg = avg_match.group(1) if avg_match else "?"
    ensure_dir()
    path = DATA / "eth-loss.csv"
    previous = ""
    if path.is_file():
        rows = list(csv.reader(path.open(encoding="utf-8")))
        if len(rows) > 1:
            previous = rows[-1][2]
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        if not path.stat().st_size:
            writer.writerow(["time", "target", "loss", "avg_ms"])
        writer.writerow([stamp(), target, loss, avg])
    say(api, [f"GW {target}", f"LOSS {loss}%  AVG {avg}ms",
              f"PREV LOSS {previous or '--'}%"])


ACTIONS = [rogue_dhcp, arp_watch, cleartext_hygiene, service_audit,
           link_health, loss_baseline]


def run(api) -> None:
    selected = 0
    while True:
        lines = [f"DEFENSIVE // {len(MENU)}"]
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
