#!/usr/bin/env python3
"""Passive wired capture with offline credential/object extraction.

Capture packets until Esc, then use tshark to pull cleartext HTTP/FTP logins,
DNS queries, NTLMSSP material and exported HTTP objects out of the capture.
No packets are injected and no interface configuration is changed. Only stdlib
and the on-device tcpdump/tshark tools are used.

Authorised penetration tests only.
"""

import datetime
import json
import os
import re
import signal
import time
from pathlib import Path

TITLE = "PCAP Extract"
VERSION = "1.0.0"

DATA = Path(os.environ.get(
    "DARKCARD_DATA", str(Path.home() / ".local/share/darkcard")))
LOCAL = DATA / "ethernet" / "eth-pcap-extract"

IFACE_RE = re.compile(r"^[A-Za-z0-9_.:@-]+$")
CRED_FILTER = ("tcp port 80 or tcp port 8080 or tcp port 21 or tcp port 23 "
               "or tcp port 110 or tcp port 143 or tcp port 445 or udp port 53")

LIVE = {"pid": 0, "iface": "", "filter": "ALL", "pcap": ""}


# -- helpers ----------------------------------------------------------------

def quote(value: object) -> str:
    text = str(value)
    return "'" + text.replace("'", "'\\''") + "'"


def run(command: str, seconds: int = 30) -> str:
    try:
        return os.popen(f"timeout {seconds} {command} 2>&1").read()
    except OSError:
        return ""


def stamp() -> str:
    return datetime.datetime.now().strftime("%Y%m%dT%H%M%S")


def ensure_dir() -> None:
    LOCAL.mkdir(parents=True, exist_ok=True)


def iface() -> str:
    out = run("ip -br link show", 8)
    for line in out.splitlines():
        name = line.split()[0] if line.split() else ""
        if name.startswith(("eth", "en")) and IFACE_RE.match(name):
            return name
    return "eth0"


def start_process(script: str, log: Path, pidfile: Path) -> int:
    ensure_dir()
    try:
        pidfile.unlink(missing_ok=True)
    except OSError:
        pass
    inner = f"echo $$ > {quote(pidfile)}; exec {script}"
    os.popen(f"setsid sh -c {quote(inner)} >> {quote(log)} 2>&1 &").read()
    for _ in range(30):
        try:
            pid = int(pidfile.read_text().strip())
            if pid > 1:
                return pid
        except (OSError, ValueError):
            pass
        time.sleep(0.1)
    return 0


def stop_process(pid: int) -> None:
    if pid <= 1:
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    for _ in range(20):
        try:
            os.killpg(pid, 0)
        except OSError:
            return
        time.sleep(0.1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


def evidence_dir() -> Path:
    try:
        import case
        if case.active():
            target = case.path("evidence")
            target.mkdir(parents=True, exist_ok=True)
            return target
    except (ImportError, RuntimeError, OSError, AttributeError):
        pass
    target = LOCAL / "evidence"
    target.mkdir(parents=True, exist_ok=True)
    return target


def record_evidence(path: Path, kind: str = "capture") -> None:
    try:
        import case
        if case.active():
            case.record(kind, path, {"tool": TITLE, "time": stamp()})
    except (ImportError, RuntimeError, OSError, ValueError, TypeError,
            AttributeError):
        pass


def field_count(path: Path) -> int:
    try:
        return len([line for line in
                    path.read_text(encoding="utf-8", errors="replace").splitlines()
                    if line.strip()])
    except OSError:
        return 0


def extract(pcap: Path, dest: Path, session: str) -> dict[str, int]:
    """Run read-only tshark extractions; return line counts per artifact."""
    specs = [
        ("http", f"tshark -r {quote(pcap)} -Y 'http.authorization' "
                 "-T fields -e frame.time -e ip.src -e http.request.method "
                 "-e http.host -e http.request.uri -e http.authorization"),
        ("ftp", f"tshark -r {quote(pcap)} -Y 'ftp' "
                "-T fields -e frame.time -e ip.src -e ftp.command "
                "-e ftp.response.arg"),
        ("dns", f"tshark -r {quote(pcap)} -Y 'dns.flags.response == 0' "
                "-T fields -e frame.time -e ip.src -e dns.qry.name"),
        ("ntlm", f"tshark -r {quote(pcap)} -Y 'ntlmssp' "
                 "-T fields -e frame.time -e ip.src -e ntlmssp.messagetype "
                 "-e ntlmssp.user_name -e ntlmssp.domain_name "
                 "-e ntlmssp.ntlmv2_hash"),
    ]
    results: dict[str, int] = {}
    for name, command in specs:
        target = dest / f"pcap-{session}-{name}.csv"
        output = run(f"{command} > {quote(target)} 2>/dev/null", 60)
        del output
        results[name] = field_count(target)
        record_evidence(target, "extract")
    objects = dest / f"pcap-{session}-objects"
    try:
        objects.mkdir(parents=True, exist_ok=True)
    except OSError:
        return results
    run(f"tshark -r {quote(pcap)} --export-objects http,{quote(objects)} "
        "-q > /dev/null 2>&1", 60)
    try:
        results["objects"] = len(list(objects.iterdir()))
    except OSError:
        results["objects"] = 0
    return results


def save_evidence(api, pcap: Path, started: float) -> None:
    dest = evidence_dir()
    session = stamp()
    results = extract(pcap, dest, session)
    try:
        os.replace(pcap, dest / f"pcap-{session}.pcap")
        record_evidence(dest / f"pcap-{session}.pcap")
    except OSError:
        pass
    summary = {
        "tool": "eth-pcap-extract",
        "title": TITLE,
        "time": datetime.datetime.now().isoformat(timespec="seconds"),
        "interface": LIVE["iface"],
        "capture_filter": LIVE["filter"],
        "duration_seconds": round(time.monotonic() - started, 1),
        "extracted": results,
        "evidence_dir": str(dest),
    }
    try:
        path = dest / f"pcap-{session}-summary.json"
        path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        record_evidence(path, "summary")
    except OSError:
        pass
    api.message([f"HTTP {results.get('http', 0)}  FTP {results.get('ftp', 0)}",
                 f"DNS {results.get('dns', 0)}  NTLM {results.get('ntlm', 0)}",
                 f"OBJECTS {results.get('objects', 0)}",
                 f"SAVED {dest.name}"], 7)


def live_lines(started: float, pcap: Path) -> list[str]:
    size = 0
    try:
        size = pcap.stat().st_size
    except OSError:
        pass
    return [
        f"RUNNING {int(time.monotonic() - started)}s",
        f"IFACE {LIVE['iface']}  {LIVE['filter']}",
        "PASSIVE / NO INJECTION",
        f"PCAP {size // 1024}KB",
        "ESC STOP + EXTRACT",
    ]


# -- payload ----------------------------------------------------------------

def run(api) -> None:
    api.screen(TITLE, [
        "AUTHORISED PENTEST ONLY",
        "Passive wired capture",
        "HTTP/FTP/DNS/NTLM extract",
        "Runs until ESC",
        "",
        "OK CONFIGURE   ESC BACK",
    ], "TCPDUMP + TSHARK")
    if api.read_key(0.15) != "ok":
        return

    name = iface()
    mode = 0
    while True:
        api.screen(TITLE, [
            f"IFACE  {name}",
            f"FILTER {('ALL', 'CRED PORTS')[mode]}",
            "1 FILTER   OK START",
            "ESC BACK",
        ], "EXPLICIT START REQUIRED")
        key = api.read_key(0.15)
        if key in ("esc", "bs", "z", "h"):
            return
        if key == "1":
            mode = 1 - mode
            continue
        if key == "ok":
            break

    ensure_dir()
    session = stamp()
    pcap = LOCAL / f"pcap-{session}.pcap"
    log = LOCAL / f"pcap-{session}.log"
    pidfile = LOCAL / "pcap.pid"
    command = f"sudo -n tcpdump -i {quote(name)} -n -s 0 -w {quote(pcap)}"
    if mode:
        command += " " + quote(CRED_FILTER)
    pid = start_process(command, log, pidfile)
    if not pid:
        api.message(["TCPDUMP START FAILED", f"CHECK {log.name}"], 6)
        return
    LIVE.update(pid=pid, iface=name, filter="CRED PORTS" if mode else "ALL",
                pcap=str(pcap))
    started = time.monotonic()
    try:
        while True:
            api.screen(TITLE, live_lines(started, pcap), "ESC STOP + EXTRACT")
            if api.read_key(0.15) in ("esc", "bs", "z", "h"):
                break
    finally:
        stop_process(pid)
        LIVE["pid"] = 0
    time.sleep(0.4)
    save_evidence(api, pcap, started)
