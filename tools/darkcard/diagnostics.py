"""Field diagnostics for DarkCard.

Collects bounded, tolerant system/device status lines.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path


def _data_root() -> Path:
    base = os.environ.get("DARKCARD_DATA")
    root = Path(base).expanduser() if base else Path.home() / ".local/share/darkcard"
    root.mkdir(parents=True, exist_ok=True)
    return root


def run(command: str, seconds: int = 10) -> str:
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


def _service_states() -> list[str]:
    out = run("systemctl --user --no-pager --plain --no-legend list-units --state=running,failed,exited 2>&1 | head -n 10", seconds=8)
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not lines:
        # fallback: try is-active for common services
        common = ["darkcard-ui.service", "darkcard-web.service", "gpsd.service"]
        states = []
        for svc in common:
            s = run(f"systemctl --user is-active {svc} 2>&1 | head -n 1", seconds=4).strip()
            if s:
                states.append(f"{svc}: {s}")
        return states or ["services: unavailable"]
    return [f"svc: {ln[:80]}" for ln in lines[:6]]


def _disk() -> str:
    try:
        usage = shutil.disk_usage(str(_data_root()))
        total_gb = usage.total / (1024 ** 3)
        free_gb = usage.free / (1024 ** 3)
        used_pct = ((usage.total - usage.free) / usage.total * 100) if usage.total else 0
        return f"disk: {free_gb:.1f}G free / {total_gb:.1f}G ({used_pct:.0f}% used)"
    except Exception as exc:
        return f"disk: unavailable ({exc})"


def _thermal() -> str:
    temps: list[str] = []
    base = Path("/sys/class/thermal")
    try:
        for zone in sorted(base.glob("thermal_zone*")):
            try:
                temp_raw = (zone / "temp").read_text(encoding="utf-8", errors="replace").strip()
                t = float(temp_raw)
                if t > 1000:
                    t = t / 1000.0
                name = zone.name
                ttype = zone / "type"
                if ttype.exists():
                    name = ttype.read_text(encoding="utf-8", errors="replace").strip() or name
                temps.append(f"{name}={t:.1f}C")
            except Exception:
                continue
    except Exception:
        pass
    return "temp: " + (", ".join(temps[:4]) if temps else "unavailable")


def _battery() -> str:
    base = Path("/sys/class/power_supply")
    try:
        for ps in sorted(base.iterdir()):
            cap = ps / "capacity"
            if cap.exists():
                try:
                    val = cap.read_text(encoding="utf-8", errors="replace").strip()
                    status = ""
                    st = ps / "status"
                    if st.exists():
                        status = st.read_text(encoding="utf-8", errors="replace").strip()
                    label = ps.name
                    extra = f" {status}" if status else ""
                    return f"battery: {label} {val}%{extra}"
                except Exception:
                    continue
    except Exception:
        pass
    return "battery: unavailable"


def _gps() -> str:
    candidates = [
        _data_root() / "wardrive" / "state.json",
        Path.home() / ".local/share/darkcard/wardrive/state.json",
    ]
    # Also try payloads/wardrive state via common location
    for path in candidates:
        try:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    # try to summarize
                    parts = []
                    for k in ("lat", "lon", "fix", "mode", "gps", "running"):
                        if k in data and data[k] not in (None, "", 0, 0.0, False):
                            parts.append(f"{k}={data[k]}")
                    if not parts:
                        parts = [f"keys={len(data)}"]
                    return "gps: " + " ".join(str(p) for p in parts[:5])
        except Exception:
            continue
    # fallback: try payload module state if importable
    try:
        import payloads  # type: ignore
        wd = payloads.LOCAL_ROOT / "wardrive" / "state.json"
        if wd.exists():
            data = json.loads(wd.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return "gps: " + json.dumps({k: data[k] for k in list(data.keys())[:4]})
    except Exception:
        pass
    return "gps: unavailable"


def _adapters() -> list[str]:
    out = run("ip -br link 2>&1 | head -n 20", seconds=6)
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not lines:
        return ["adapter: unavailable"]
    return [f"adapter: {ln[:80]}" for ln in lines[:8]]


def _keyboard(launcher=None) -> str:
    if launcher is not None:
        for attr in ("keyboard_path", "keyboard", "keys"):
            val = getattr(launcher, attr, None)
            if isinstance(val, str) and val:
                return f"keyboard: {val}"
            if val is not None and hasattr(val, "path"):
                try:
                    return f"keyboard: {getattr(val, 'path')}"
                except Exception:
                    pass
    # fallback common paths
    for path in ("/dev/input/event0", "/dev/input/by-path/platform-i2c-keys-event"):
        if Path(path).exists():
            return f"keyboard: {path}"
    return "keyboard: unknown"


def _dmesg() -> list[str]:
    out = run("dmesg -T 2>&1 | tail -n 3", seconds=6)
    lines = [ln.rstrip() for ln in out.splitlines() if ln.strip()]
    if not lines:
        out = run("dmesg 2>&1 | tail -n 3", seconds=6)
        lines = [ln.rstrip() for ln in out.splitlines() if ln.strip()]
    if not lines:
        return ["dmesg: unavailable"]
    return [f"dmesg: {ln[:120]}" for ln in lines[-3:]]


def collect(launcher=None) -> list[str]:
    """Collect bounded diagnostics lines."""
    lines: list[str] = []
    try:
        lines.extend(_service_states())
    except Exception as exc:
        lines.append(f"services: error {exc}")
    try:
        lines.append(_disk())
    except Exception as exc:
        lines.append(f"disk: error {exc}")
    try:
        lines.append(_thermal())
    except Exception as exc:
        lines.append(f"temp: error {exc}")
    try:
        lines.append(_battery())
    except Exception as exc:
        lines.append(f"battery: error {exc}")
    try:
        lines.append(_gps())
    except Exception as exc:
        lines.append(f"gps: error {exc}")
    try:
        lines.extend(_adapters())
    except Exception as exc:
        lines.append(f"adapter: error {exc}")
    try:
        lines.append(_keyboard(launcher))
    except Exception as exc:
        lines.append(f"keyboard: error {exc}")
    try:
        lines.extend(_dmesg())
    except Exception as exc:
        lines.append(f"dmesg: error {exc}")
    return lines
