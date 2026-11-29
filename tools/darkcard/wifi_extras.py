"""Field Wi-Fi extras for DarkCard.

All writes go under DARKCARD_DATA (default ~/.local/share/darkcard).
Imports are bare-name friendly when tools/darkcard is on sys.path.
"""

from __future__ import annotations

import csv
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path


def _data_root() -> Path:
    base = os.environ.get("DARKCARD_DATA")
    root = Path(base).expanduser() if base else Path.home() / ".local/share/darkcard"
    root.mkdir(parents=True, exist_ok=True)
    return root


DATA = _data_root()
WIFI_DIR = DATA / "wifi"
UPLOADS = DATA / "uploads.jsonl"
WARDROVE_CONFIG = (Path(os.environ.get("DARKCARD_DATA") or
                        Path.home() / ".local/share/darkcard") /
                   "wardrive" / "config.json")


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


def _ensure_wifi_dir() -> Path:
    # Recompute in case DARKCARD_DATA changed (tests set env before import, but be safe).
    global DATA, WIFI_DIR, UPLOADS
    DATA = _data_root()
    WIFI_DIR = DATA / "wifi"
    UPLOADS = DATA / "uploads.jsonl"
    WIFI_DIR.mkdir(parents=True, exist_ok=True)
    return WIFI_DIR


def _channel_band_sets() -> dict[str, list[int]]:
    return {
        "a": [36, 40, 44, 48, 149, 153, 157, 161, 165],
        "b": [1, 6, 11],
        "g": [1, 6, 11],
        "bg": [1, 6, 11],
        "abg": [1, 6, 11, 36, 40, 44, 48, 149, 153, 157, 161, 165],
        "2g": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11],
        "5g": [36, 40, 44, 48, 149, 153, 157, 161, 165],
        "6g": [1, 5, 9, 13, 17, 21, 25, 29, 33, 37],
    }


def channel_plan(band: str = "abg", count: int = 6, dwell: int = 5) -> list[int]:
    """Return a real 802.11 channel plan with no duplicates."""
    band_key = (band or "abg").lower().strip()
    channels = list(_channel_band_sets().get(band_key, _channel_band_sets()["abg"]))
    seen: set[int] = set()
    plan: list[int] = []
    for ch in channels:
        if ch not in seen:
            seen.add(ch)
            plan.append(ch)
        if len(plan) >= max(0, int(count)):
            break
    # dwell is accepted for API compatibility; callers may use it for scheduling.
    _ = int(dwell)
    return plan


def _latest_airodump_csv(prefix: Path) -> Path | None:
    candidates = sorted(prefix.parent.glob(prefix.name + "*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0] if candidates else None


def _estimate_packets(csv_path: Path | None) -> int:
    if not csv_path or not csv_path.exists():
        return 0
    try:
        text = csv_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    # airodump CSV has AP and station sections; count data rows roughly.
    count = 0
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        if re.match(r"^[0-9A-Fa-f:]{17}$", parts[0]):
            count += 1
    return count


def pmkid_capture(iface: str, seconds: int = 30, channel: int | None = None) -> dict:
    """Bounded airodump-ng capture for PMKID/EAPOL evidence."""
    wifi_dir = _ensure_wifi_dir()
    ts = int(time.time())
    prefix = wifi_dir / f"pmkid_{iface}_{ts}"
    cmd = [
        "sudo", "-n", "timeout", str(max(1, int(seconds))),
        "airodump-ng", "--output-format", "pcap,csv",
        "-w", str(prefix),
    ]
    if channel is not None:
        cmd += ["--channel", str(int(channel))]
    cmd.append(str(iface))

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=max(1, int(seconds)) + 5)
        output = (proc.stdout or "") + (proc.stderr or "")
        rc = proc.returncode
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        err = exc.stderr or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", errors="replace")
        if isinstance(err, bytes):
            err = err.decode("utf-8", errors="replace")
        output = out + err
        rc = 124
    except OSError as exc:
        output = str(exc)
        rc = 127

    csv_path = _latest_airodump_csv(prefix)
    pcap_candidates = sorted(prefix.parent.glob(prefix.name + "*.cap"), key=lambda p: p.stat().st_mtime, reverse=True)
    pcap_path = pcap_candidates[0] if pcap_candidates else prefix.with_suffix(".cap")
    packets = _estimate_packets(csv_path)
    return {
        "path": str(csv_path) if csv_path else str(prefix) + "-01.csv",
        "packets": packets,
        "pcap_path": str(pcap_path),
        "iface": iface,
        "seconds": int(seconds),
        "channel": channel,
        "returncode": rc,
        "output": output[-400:],
    }


def handshake_quality(log_path: Path) -> dict:
    """Parse airodump CSV/log for EAPOL count, SNR, BSSID.

    Tolerant of missing or malformed files.
    """
    result = {
        "eapol_count": 0,
        "snr": None,
        "bssid": "",
        "path": str(log_path),
        "present": False,
        "half": False,
        "complete": False,
    }
    try:
        if not log_path.exists():
            return result
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return result

    result["present"] = True
    lines = text.splitlines()
    eapol = 0
    bssid = ""
    snr: int | None = None

    # Log-style detection. A half handshake is evidence of EAPOL traffic, but
    # it must never be labelled as a completed handshake.
    for line in lines:
        low = line.lower()
        if "wpa half" in low:
            result["half"] = True
            continue
        if "wpa handshake" in low:
            result["complete"] = True
        if "eapol" in low or "wpa handshake" in low or "handshake" in low:
            # Count explicit mentions; avoid double-counting same line badly
            eapol += max(1, low.count("eapol")) if "eapol" in low else 1
            m = re.search(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})", line)
            if m and not bssid:
                bssid = m.group(1).lower()

    # CSV-style detection (airodump-ng -01.csv)
    # AP section: BSSID, First time seen, Last time seen, channel, Speed, Privacy, Cipher, Authentication, Power, ...
    try:
        rows = list(csv.reader(lines))
    except Exception:
        rows = []

    ap_header = None
    for idx, row in enumerate(rows):
        if not row:
            continue
        first = row[0].strip().lower()
        if first == "bssid":
            ap_header = [c.strip().lower() for c in row]
            # parse AP rows until station header or blank
            for ap_row in rows[idx + 1:]:
                if not ap_row:
                    break
                if ap_row[0].strip().lower().startswith("station mac"):
                    break
                if len(ap_row) < 10:
                    continue
                cand_bssid = ap_row[0].strip()
                if not re.match(r"^[0-9A-Fa-f:]{17}$", cand_bssid):
                    continue
                if not bssid:
                    bssid = cand_bssid.lower()
                # Power/SNR column
                try:
                    power_idx = ap_header.index("power") if ap_header and "power" in ap_header else 8
                except Exception:
                    power_idx = 8
                if power_idx < len(ap_row):
                    try:
                        val = int(ap_row[power_idx].strip())
                        # airodump reports signal as negative dBm; treat as SNR proxy if reasonable
                        if snr is None or val > snr:
                            snr = val
                    except Exception:
                        pass
            break

    # If log had no explicit eapol count but file name hints capture, keep 0.
    # Also look for "EAPOL" in raw text as fallback count.
    if eapol == 0:
        eapol = len(re.findall(r"\bEAPOL\b", text, flags=re.IGNORECASE))

    result["eapol_count"] = int(eapol)
    # Only an explicit airodump "WPA handshake" line proves completion here;
    # a raw EAPOL counter can be a partial exchange or a log annotation.
    result["snr"] = snr
    result["bssid"] = bssid
    return result


def _load_wardrive_config() -> dict:
    # Wardrive config lives at ~/.local/share/darkcard/wardrive/config.json by default,
    # but respect DARKCARD_DATA for the base if the standard layout is used.
    candidates = [
        _data_root() / "wardrive" / "config.json",
        Path.home() / ".local/share/darkcard/wardrive/config.json",
    ]
    for path in candidates:
        try:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            continue
    return {}


def _normalise_wigle(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    if value.lower().startswith("basic "):
        return value
    if ":" in value:
        import base64

        token = base64.b64encode(value.encode("utf-8")).decode("ascii")
        return "Basic " + token
    return value


def _wigle_credential(cfg: dict) -> str:
    """Build WiGLE Basic auth from its two API values, with legacy fallback."""
    name = str(cfg.get("wigle_api_name", "") or "").strip()
    token = str(cfg.get("wigle_api_token", "") or "").strip()
    if name and token:
        import base64

        encoded = base64.b64encode(
            f"{name}:{token}".encode("utf-8")).decode("ascii")
        return "Basic " + encoded
    return _normalise_wigle(
        str(cfg.get("wigle_token", "") or cfg.get("wigle", "") or ""))


def _upload_accepted(service: str, status: int, text: str) -> bool:
    low = text.lower().replace(" ", "").replace("\n", "")
    if '"success":false' in low or '"ok":false' in low:
        return False
    if service == "wigle":
        return '"success":true' in low
    return any(marker in low for marker in (
        '"ok":true', '"success":true', '"duplicate_upload"', '"job_id"'))


def _retry_after(headers: dict, attempt: int) -> float:
    try:
        return min(30.0, max(0.0, float(headers.get("Retry-After", ""))))
    except (TypeError, ValueError):
        return min(4.0, 1.0 * (2 ** attempt))


def _post_upload(service: str, file_path: Path, cfg: dict) -> tuple[bool, str]:
    wigle_url = "https://api.wigle.net/api/v2/file/upload"
    wdg_url = "https://wdgwars.pl/api/upload-csv"
    service = (service or "").lower().strip()
    if service not in ("wigle", "wdg"):
        return False, f"skip unknown service {service}"

    if not file_path.exists():
        return False, f"missing {file_path.name}"

    boundary = f"DarkCardBoundary{int(time.time() * 1000)}"
    try:
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{file_path.name}"\r\n'
            "Content-Type: text/csv\r\n\r\n"
        ).encode("utf-8") + file_path.read_bytes() + f"\r\n--{boundary}--\r\n".encode("utf-8")
    except OSError as exc:
        return False, f"read failed {file_path.name}: {exc}"

    headers = {
        "User-Agent": "DarkCard-WifiExtras/2.0",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }
    if service == "wigle":
        token = _wigle_credential(cfg)
        if not token:
            return False, f"no wigle key for {file_path.name}"
        headers["Authorization"] = token
        url = wigle_url
    else:
        key = (str(cfg.get("wdgwars_key", "") or cfg.get("wdg_key", "") or
                   cfg.get("wdg", "") or "").strip())
        if len(key) < 8 or any(char.isspace() for char in key):
            return False, f"no wdg key for {file_path.name}"
        headers["X-API-Key"] = key
        url = wdg_url

    for attempt in range(3):
        status = 0
        response_headers: dict = {}
        try:
            req = urllib.request.Request(url, data=body, headers=headers,
                                         method="POST")
            with urllib.request.urlopen(req, timeout=45) as resp:
                text = resp.read().decode("utf-8", errors="replace")
                status = getattr(resp, "status", 200)
                response_headers = (dict(resp.headers.items())
                                    if getattr(resp, "headers", None) else {})
        except urllib.error.HTTPError as exc:
            status = exc.code
            response_headers = dict(exc.headers.items()) if exc.headers else {}
            try:
                text = exc.read().decode("utf-8", errors="replace")
            except Exception:
                text = ""
        except Exception as exc:
            text = str(exc)
        if _upload_accepted(service, status, text):
            return True, f"uploaded {service} {file_path.name}"
        if status not in (408, 425, 429, 500, 502, 503, 504) or attempt == 2:
            return False, (f"upload rejected {service} {file_path.name} "
                           f"(status {status})")
        time.sleep(_retry_after(response_headers, attempt))
    return False, f"upload failed {service} {file_path.name}"


def _wardrive_marker(service: str, file_path: Path) -> Path:
    suffix = ".wigle.uploaded" if service == "wigle" else ".wdg.uploaded"
    return Path(str(file_path) + suffix)


def retry_uploads() -> list[str]:
    """Retry pending upload queue entries for wigle/wdg services."""
    data_root = _data_root()
    queue_path = data_root / "uploads.jsonl"
    if not queue_path.exists():
        return []

    try:
        lines = queue_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    entries: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                entries.append(obj)
        except Exception:
            continue

    if not entries:
        try:
            queue_path.unlink()
        except OSError:
            pass
        return []

    cfg = _load_wardrive_config()
    messages: list[str] = []
    remaining: list[dict] = []

    for entry in entries:
        service = str(entry.get("service", "") or entry.get("target", "")).lower().strip()
        if service not in ("wigle", "wdg"):
            remaining.append(entry)
            continue
        raw_path = entry.get("path") or entry.get("file") or entry.get("csv")
        if not raw_path:
            messages.append(f"skip {service}: no path")
            continue
        file_path = Path(str(raw_path)).expanduser()
        if not file_path.is_absolute():
            file_path = (data_root / file_path).resolve()
        else:
            file_path = file_path.resolve()
        # The queue is only allowed to submit wardrive CSVs. A hand-edited
        # queue must not turn `retry_uploads()` into a general file uploader.
        allowed = (data_root / "wardrive" / "files").resolve()
        if (file_path.parent != allowed or file_path.suffix != ".csv" or
                not file_path.name.startswith("wd-")):
            messages.append(f"skip {service}: outside wardrive files")
            continue
        marker = _wardrive_marker(service, file_path)
        if marker.exists():
            # The wardrive payload already uploaded this exact file; honour
            # its marker so the tools layer cannot submit it twice.
            continue
        ok, msg = _post_upload(service, file_path, cfg)
        messages.append(msg)
        if ok:
            try:
                marker.write_text("ok\n", encoding="utf-8")
            except OSError:
                pass
        else:
            remaining.append(entry)

    try:
        if remaining:
            queue_path.write_text(
                "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in remaining),
                encoding="utf-8",
            )
        else:
            queue_path.unlink()
    except OSError:
        pass

    return messages
