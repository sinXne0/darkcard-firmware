"""Field Ethernet/Wired extras for DarkCard.

All writes go under DARKCARD_DATA (default ~/.local/share/darkcard).
Passive, bounded collectors; sudo -n where needed.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path


def _data_root() -> Path:
    base = os.environ.get("DARKCARD_DATA")
    root = Path(base).expanduser() if base else Path.home() / ".local/share/darkcard"
    root.mkdir(parents=True, exist_ok=True)
    return root


def shell(command: str, seconds: int = 30) -> str:
    """Run a bounded shell command and return combined output."""
    try:
        proc = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=max(1, seconds),
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        err = exc.stderr or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", errors="replace")
        if isinstance(err, bytes):
            err = err.decode("utf-8", errors="replace")
        return out + err
    except OSError as exc:
        return str(exc)
    return (proc.stdout or "") + (proc.stderr or "")


def _quote(value: object) -> str:
    text = str(value)
    return "'" + text.replace("'", "'\\''") + "'"


def _iface_ok(iface: str) -> bool:
    return bool(re.match(r"^[A-Za-z0-9_.:@-]+$", iface or ""))


def lldp_neighbors(iface: str, seconds: int = 20) -> list[dict]:
    """Passive LLDP/CDP neighbor discovery via tcpdump."""
    if not _iface_ok(iface):
        return []
    cmd = (
        f"sudo -n timeout {max(1, int(seconds))} tcpdump -nn -vv -i {_quote(iface)} "
        "'ether proto 0x88cc or ether[20:2] == 0x2000' -c 20"
    )
    out = shell(cmd, seconds=max(1, int(seconds)) + 5)
    return parse_lldp_neighbors(out)


def parse_lldp_neighbors(text: str) -> list[dict]:
    neighbors: list[dict] = []
    current: dict[str, str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if "LLDP" in line or "CDP" in line or "Cisco Discovery Protocol" in line:
            if current:
                neighbors.append(current)
            proto = "CDP" if ("CDP" in line or "Cisco Discovery Protocol" in line) else "LLDP"
            current = {"protocol": proto, "chassis": "", "port": "", "raw": line[:120]}
            continue
        if current is None:
            # Sometimes tcpdump prints fields without explicit header in same block; be tolerant
            if re.search(r"System Name|Device ID|Port ID|Port Description|Chassis", line, re.I):
                current = {"protocol": "LLDP", "chassis": "", "port": "", "raw": line[:120]}
            else:
                continue

        m = re.search(r"(?:System Name|Device ID|Chassis ID TLV.*?|Chassis ID|SysName)\s*[:\-]\s*(.+)", line, re.I)
        if m and not current.get("chassis"):
            current["chassis"] = m.group(1).strip().strip("'\"")
            continue
        # CDP Device-ID sometimes appears as 'Device-ID (0x01), value length: ...: NAME'
        m = re.search(r"Device-ID[^:]*:\s*(.+)", line, re.I)
        if m and not current.get("chassis"):
            current["chassis"] = m.group(1).strip().strip("'\"")
            continue

        m = re.search(r"(?:Port ID|Port Description|Port-ID|Interface)\s*[:\-]\s*(.+)", line, re.I)
        if m and not current.get("port"):
            current["port"] = m.group(1).strip().strip("'\"")
            continue

        # Heuristic: subtype lines like "Subtype Interface Name (6), value length: 4: gi1"
        m = re.search(r"Subtype\s+.*value length.*:\s*(.+)", line, re.I)
        if m and "port" in line.lower() and not current.get("port"):
            current["port"] = m.group(1).strip().strip("'\"")

    if current:
        neighbors.append(current)

    # Deduplicate simple cases
    deduped: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for n in neighbors:
        key = (n.get("protocol", ""), n.get("chassis", ""), n.get("port", ""))
        if key in seen and any(key):
            continue
        if any(key):
            seen.add(key)
        deduped.append({k: v for k, v in n.items() if k != "raw" or v})
    return deduped


def dhcp_fingerprint(iface: str, seconds: int = 30) -> list[dict]:
    """Passive DHCP fingerprinting via tcpdump."""
    if not _iface_ok(iface):
        return []
    cmd = (
        f"sudo -n timeout {max(1, int(seconds))} tcpdump -nn -vv -i {_quote(iface)} "
        "'udp port 67 or udp port 68' -c 50"
    )
    out = shell(cmd, seconds=max(1, int(seconds)) + 5)
    return parse_dhcp_fingerprint(out)


def parse_dhcp_fingerprint(text: str) -> list[dict]:
    entries: list[dict] = []
    current: dict[str, str] | None = None

    def flush() -> None:
        nonlocal current
        if current and any(current.get(k) for k in ("server_id", "vendor_class", "option_56", "client_ip")):
            entries.append(current)
        current = None

    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            continue
        # New packet heuristic
        if re.search(r"\bIP\b.*>\s*.*\.67\b|\bIP\b.*>\s*.*\.68\b|BOOTP/DHCP", stripped):
            if current is None:
                current = {"server_id": "", "vendor_class": "", "option_56": "", "client_ip": ""}
            # extract IPs
            m = re.search(r"\b(\d+\.\d+\.\d+\.\d+)\.\d+\s*>\s*(\d+\.\d+\.\d+\.\d+)\.\d+", stripped)
            if m and not current.get("client_ip"):
                current["client_ip"] = m.group(1)

        if current is None and re.search(r"Server-ID|Vendor-Class|Option 56|MSZ", stripped, re.I):
            current = {"server_id": "", "vendor_class": "", "option_56": "", "client_ip": ""}

        if current is None:
            continue

        m = re.search(r"Server-ID(?:\s+Option\s*\d+)?[^:]*:\s*([0-9.]+)", stripped, re.I)
        if m:
            current["server_id"] = m.group(1)
        m = re.search(r"Vendor-Class(?:\s+Option\s*\d+)?[^:]*:\s*(.+)", stripped, re.I)
        if m:
            current["vendor_class"] = m.group(1).strip().strip('"')
        m = re.search(r"Option\s*56[^:]*:\s*(.+)", stripped, re.I)
        if m:
            current["option_56"] = m.group(1).strip().strip('"')
        # DHCP message type or end can indicate boundary, but be lenient
        if stripped.startswith("STAMP") or stripped.startswith("-----"):
            flush()

    flush()

    # Dedup
    deduped: list[dict] = []
    seen: set[tuple[str, str, str, str]] = set()
    for e in entries:
        key = (e.get("server_id", ""), e.get("vendor_class", ""), e.get("option_56", ""), e.get("client_ip", ""))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(e)
    return deduped


def mdns_discovery(iface: str, seconds: int = 20) -> list[dict]:
    """Passive mDNS discovery via tcpdump."""
    if not _iface_ok(iface):
        return []
    cmd = (
        f"sudo -n timeout {max(1, int(seconds))} tcpdump -nn -vv -i {_quote(iface)} "
        "'udp port 5353' -c 50"
    )
    out = shell(cmd, seconds=max(1, int(seconds)) + 5)
    return parse_mdns_discovery(out)


def parse_mdns_discovery(text: str) -> list[dict]:
    results: list[dict] = []
    seen: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        # PTR records often appear as "PTR name.local." or "name.local. PTR"
        for m in re.finditer(r"\bPTR\s+([A-Za-z0-9_.-]+\.local\.?)", line, re.I):
            name = m.group(1).rstrip(".")
            if name and name.lower() not in seen:
                seen.add(name.lower())
                results.append({"name": name, "type": "PTR"})
        for m in re.finditer(r"([A-Za-z0-9_.-]+\.local\.?)\s+.*\bPTR\b", line, re.I):
            name = m.group(1).rstrip(".")
            if name and name.lower() not in seen:
                seen.add(name.lower())
                results.append({"name": name, "type": "PTR"})
        # Also capture SRV/A/AAAA service names
        for m in re.finditer(r"\b([A-Za-z0-9_.-]+(?:\._tcp|\._udp)\.local\.?)\b", line, re.I):
            name = m.group(1).rstrip(".")
            key = name.lower()
            if key not in seen:
                seen.add(key)
                results.append({"name": name, "type": "service"})
    return results


def llmnr_discovery(iface: str, seconds: int = 20) -> list[dict]:
    """Passive LLMNR discovery via tcpdump."""
    if not _iface_ok(iface):
        return []
    cmd = (
        f"sudo -n timeout {max(1, int(seconds))} tcpdump -nn -vv -i {_quote(iface)} "
        "'udp port 5355' -c 50"
    )
    out = shell(cmd, seconds=max(1, int(seconds)) + 5)
    return parse_llmnr_discovery(out)


def parse_llmnr_discovery(text: str) -> list[dict]:
    results: list[dict] = []
    seen: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        # LLMNR queries/responses often show "A? name." or "AAAA? name." or "QM? name"
        for m in re.finditer(r"\b(?:A|AAAA|ANY|PTR)\??\s+([A-Za-z0-9_.-]+)\.?(?:\s|$|,)", line):
            name = m.group(1).strip(".")
            if not name or name.lower() in ("in", "class", "udp", "llmnr"):
                continue
            # skip IP-like tokens
            if re.match(r"^\d+\.\d+\.\d+\.\d+$", name):
                continue
            key = name.lower()
            if key not in seen:
                seen.add(key)
                results.append({"name": name, "type": "query"})
        # Also capture "Name: foo" style
        for m in re.finditer(r"\bName\s*[:=]\s*([A-Za-z0-9_.-]+)", line, re.I):
            name = m.group(1).strip(".")
            key = name.lower()
            if name and key not in seen and not re.match(r"^\d+\.\d+\.\d+\.\d+$", name):
                seen.add(key)
                results.append({"name": name, "type": "name"})
    return results


def link_trend(iface: str, samples: int = 5, gap: int = 5) -> list[dict]:
    """Collect bounded ethtool -S snapshots for error/drop counters."""
    if not _iface_ok(iface):
        return []
    samples = max(1, int(samples))
    gap = max(0, int(gap))
    trend: list[dict] = []
    for i in range(samples):
        ts = time.time()
        cmd = f"sudo -n ethtool -S {_quote(iface)}"
        out = shell(cmd, seconds=10)
        counters: dict[str, int] = {}
        for raw in out.splitlines():
            m = re.match(r"^\s*([A-Za-z0-9_.:-]+):\s*(-?\d+)\s*$", raw)
            if not m:
                continue
            key = m.group(1)
            if re.search(r"(error|drop|miss|crc|fail|collision)", key, re.I):
                try:
                    counters[key] = int(m.group(2))
                except Exception:
                    pass
        trend.append({
            "timestamp": ts,
            "iface": iface,
            "counters": counters,
            "sample": i + 1,
        })
        if i < samples - 1 and gap > 0:
            time.sleep(gap)
    return trend
