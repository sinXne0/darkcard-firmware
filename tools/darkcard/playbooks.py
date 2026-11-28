"""Field playbooks for DarkCard.

Playbooks orchestrate bounded command steps via jobs, with optional case/report integration.
"""

from __future__ import annotations

from typing import Any

try:
    import case  # type: ignore
except Exception:  # pragma: no cover - optional dependency in tests/runtime
    case = None  # type: ignore

try:
    import jobs  # type: ignore
except Exception:  # pragma: no cover
    jobs = None  # type: ignore

try:
    import reports  # type: ignore
except Exception:  # pragma: no cover
    reports = None  # type: ignore


PLAYBOOKS: dict[str, dict] = {
    "WIRELESS SWEEP": {
        "name": "WIRELESS SWEEP",
        "description": "Bounded wireless survey and capture workflow.",
        "steps": [
            {
                "label": "Check wireless interfaces",
                "command": ["ip", "link", "show"],
                "timeout": 10,
                "active": False,
                "evidence_kind": "wifi_ifaces",
            },
            {
                "label": "Passive wireless scan",
                "command": ["iw", "dev"],
                "timeout": 15,
                "active": False,
                "evidence_kind": "wifi_scan",
            },
            {
                "label": "Capture PMKID window",
                "command": ["echo", "pmkid-capture-placeholder"],
                "timeout": 30,
                "active": True,
                "evidence_kind": "pmkid",
            },
            {
                "label": "Build wireless report",
                "action": "report",
                "fmt": "md",
                "timeout": 30,
                "active": False,
            },
        ],
    },
    "WIRED ASSESSMENT": {
        "name": "WIRED ASSESSMENT",
        "description": "Bounded wired discovery and assessment workflow.",
        "steps": [
            {
                "label": "Link status",
                "command": ["ip", "-br", "link"],
                "timeout": 10,
                "active": False,
                "evidence_kind": "eth_link",
            },
            {
                "label": "LLDP/CDP listen",
                "command": ["echo", "lldp-listen-placeholder"],
                "timeout": 20,
                "active": False,
                "evidence_kind": "lldp",
            },
            {
                "label": "Active service scan",
                "command": ["echo", "service-scan-placeholder"],
                "timeout": 60,
                "active": True,
                "evidence_kind": "eth_scan",
                "target_kind": "subnet",
                "target": "local",
            },
            {
                "label": "Bundle evidence",
                "action": "bundle",
                "timeout": 30,
                "active": False,
            },
        ],
    },
    "EVIDENCE EXPORT": {
        "name": "EVIDENCE EXPORT",
        "description": "Bundle and export collected evidence.",
        "steps": [
            {
                "label": "Build report",
                "action": "report",
                "fmt": "md",
                "timeout": 30,
                "active": False,
            },
            {
                "label": "Bundle case",
                "action": "bundle",
                "timeout": 30,
                "active": False,
            },
        ],
    },
}


def _confirm_active(launcher: Any, label: str) -> bool:
    """Require OK to proceed or ESC to skip for active steps."""
    if launcher is None:
        return True
    try:
        launcher.message(["ACTIVE STEP", label[:20], "OK RUN  ESC SKIP"], seconds=2)
    except Exception:
        pass
    while True:
        try:
            key = launcher.read_key(0.15)
        except Exception:
            return False
        if key is None:
            continue
        k = str(key).lower()
        if k in ("ok", "enter", "y"):
            return True
        if k in ("esc", "back", "n", "q"):
            return False


def _in_scope(step: dict) -> bool:
    target = step.get("target")
    kind = step.get("target_kind") or step.get("kind")
    if not target or not kind:
        return True
    if case is None:
        return True
    fn = getattr(case, "in_scope", None)
    if not callable(fn):
        return True
    try:
        return bool(fn(kind, target))
    except Exception:
        return False


def _record(kind: str, source: str, metadata: dict) -> None:
    if case is None:
        return
    fn = getattr(case, "record", None)
    if not callable(fn):
        return
    try:
        fn(kind, source, metadata)
    except Exception:
        pass


def run(name: str, launcher: Any = None, confirm: bool = True) -> list[str]:
    """Run a named playbook and return result lines."""
    pb = PLAYBOOKS.get(name)
    if not pb:
        return [f"UNKNOWN PLAYBOOK: {name}"]

    results: list[str] = [f"PLAYBOOK: {name}"]
    steps = pb.get("steps", []) or []
    for idx, step in enumerate(steps, 1):
        label = str(step.get("label", f"step {idx}"))
        active = bool(step.get("active", False))
        action = step.get("action")
        command = step.get("command")
        timeout = int(step.get("timeout", 30) or 30)
        evidence_kind = str(step.get("evidence_kind", label.lower().replace(" ", "_")))

        if not _in_scope(step):
            msg = f"SKIP {label}: out of scope"
            results.append(msg)
            _record("playbook_skip", name, {"label": label, "reason": "out_of_scope"})
            continue

        if active and confirm and launcher is not None:
            if not _confirm_active(launcher, label):
                msg = f"SKIP {label}: user declined"
                results.append(msg)
                _record("playbook_skip", name, {"label": label, "reason": "declined"})
                continue

        try:
            if action == "bundle":
                if case is None or not callable(getattr(case, "bundle", None)):
                    results.append(f"ERR {label}: case.bundle unavailable")
                else:
                    out = case.bundle()
                    results.append(f"OK {label}: {out}")
                    _record("playbook_bundle", name, {"label": label, "output": str(out)})
                continue

            if action == "report":
                fmt = str(step.get("fmt", "md"))
                if reports is None or not callable(getattr(reports, "build", None)):
                    results.append(f"ERR {label}: reports.build unavailable")
                else:
                    out = reports.build(fmt)
                    results.append(f"OK {label}: {out}")
                    _record("playbook_report", name, {"label": label, "output": str(out), "fmt": fmt})
                continue

            if command:
                if jobs is None or not callable(getattr(jobs, "start", None)):
                    results.append(f"ERR {label}: jobs.start unavailable")
                else:
                    job_id = jobs.start(label, list(command), timeout, evidence_kind)
                    results.append(f"OK {label}: job {job_id}")
                    _record("playbook_job", name, {"label": label, "job": str(job_id), "command": list(command)})
                continue

            results.append(f"SKIP {label}: no action")
        except Exception as exc:
            results.append(f"ERR {label}: {exc}")

    return results
