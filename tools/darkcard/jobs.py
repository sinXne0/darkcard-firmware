#!/usr/bin/env python3
"""Supervised background subprocess jobs for DarkCard case work.

Every job is a real subprocess started in a daemon thread, never a shell.
Metadata and captured output live under ``$DARKCARD_DATA/jobs``; importing this
module creates no directories and starts no processes.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

try:
    import case
except ImportError:  # imported as tools.darkcard.jobs
    from . import case

_DEFAULT_DATA = Path.home() / ".local/share/darkcard"
DATA = Path(os.environ.get("DARKCARD_DATA", str(_DEFAULT_DATA)))

TERMINAL = ("done", "failed", "cancelled")
MAX_JOBS = 50
MAX_AGE_SECONDS = 7 * 24 * 3600
TERMINATE_GRACE = 1.0
_LOCK = threading.Lock()
_PROCESSES: dict[str, subprocess.Popen] = {}
_CANCELLED: set[str] = set()


def _data() -> Path:
    """Return the data root, honouring DARKCARD_DATA changes after import."""
    global DATA
    value = os.environ.get("DARKCARD_DATA")
    if value is not None:
        candidate = Path(value)
        if candidate != DATA:
            DATA = candidate
    return DATA


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _jobs_dir() -> Path:
    return _data() / "jobs"


def _safe_id(job_id: object) -> str | None:
    text = str(job_id)
    if not text or text.startswith(".") or Path(text).name != text:
        return None
    return text


def _job_path(job_id: str) -> Path:
    return _jobs_dir() / f"{job_id}.json"


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(
            json.dumps(value, indent=2, sort_keys=True, default=str) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_entry_unlocked(job_id: str) -> dict | None:
    safe = _safe_id(job_id)
    if safe is None:
        return None
    return _read_json(_job_path(safe))


def _write_locked(job_id: str, changes: dict) -> dict | None:
    """Update one job while the caller holds _LOCK."""
    entry = _read_entry_unlocked(job_id)
    if entry is None:
        return None
    entry.update(changes)
    _write_json(_job_path(str(entry["id"])), entry)
    return entry


def _update(job_id: str, changes: dict) -> dict | None:
    with _LOCK:
        return _write_locked(job_id, changes)


def _finish(job_id: str, status: str, returncode: int | None,
            error: str = "") -> dict | None:
    """Record a terminal status; an explicit cancellation always wins."""
    with _LOCK:
        cancelled = job_id in _CANCELLED
        return _write_locked(job_id, {
            "status": "cancelled" if cancelled else status,
            "finished_at": _now(),
            "returncode": returncode,
            "error": "" if cancelled else error,
        })


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except (OSError, AttributeError, TypeError):
        try:
            proc.send_signal(sig)
        except (OSError, ValueError):
            pass


def _stop_process(proc: subprocess.Popen) -> None:
    _signal_group(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=TERMINATE_GRACE)
    except subprocess.TimeoutExpired:
        _signal_group(proc, signal.SIGKILL)


def _record_evidence(job_id: str, entry: dict) -> None:
    """Attach a successful job's captured output to the active case."""
    try:
        if not case.active():
            return
        output = Path(str(entry.get("output", "")))
        if not output.is_file() or output.stat().st_size == 0:
            return
        record = case.record(entry.get("evidence_kind") or "job", output, {
            "job_id": job_id,
            "label": entry.get("label", ""),
            "command": entry.get("command", []),
            "status": "done",
        })
        _update(job_id, {"evidence": record})
    except Exception as exc:  # never turn a successful job into a failure
        _update(job_id, {"evidence_error": str(exc)})


def _run(job_id: str) -> None:
    with _LOCK:
        entry = _read_entry_unlocked(job_id)
        cancelled = job_id in _CANCELLED
    if entry is None:
        return
    if cancelled:
        _finish(job_id, "cancelled", None)
        return

    output = Path(str(entry.get("output", "")))
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        handle = output.open("ab")
    except OSError as exc:
        _finish(job_id, "failed", None, f"output error: {exc}")
        return

    with handle:
        try:
            proc = subprocess.Popen(
                list(entry.get("command", [])),
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            _finish(job_id, "failed", None, str(exc))
            return

        with _LOCK:
            _PROCESSES[job_id] = proc
            cancelled = job_id in _CANCELLED
        _update(job_id, {
            "status": "running", "started_at": _now(), "pid": proc.pid,
        })
        if cancelled:
            _stop_process(proc)
            with _LOCK:
                _PROCESSES.pop(job_id, None)
            _finish(job_id, "cancelled", proc.poll())
            return

        timeout = max(0, int(entry.get("timeout", 120)))
        error = ""
        try:
            returncode = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _stop_process(proc)
            try:
                returncode = proc.wait(timeout=TERMINATE_GRACE)
            except subprocess.TimeoutExpired:
                returncode = proc.poll()
            error = f"timeout after {timeout}s"
            status = "failed"
        else:
            status = "done" if returncode == 0 else "failed"
            if returncode != 0:
                error = f"exit code {returncode}"
        finally:
            with _LOCK:
                _PROCESSES.pop(job_id, None)

        handle.flush()
        finished = _finish(job_id, status, returncode, error)
        if finished and finished.get("status") == "done":
            _record_evidence(job_id, entry)


def start(label: str, command: list[str], timeout: int = 120,
          evidence_kind: str = "") -> str:
    """Queue a command and return its job id."""
    argv = [str(part) for part in command]
    if not argv:
        raise ValueError("command must not be empty")
    job_id = (
        f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-"
        f"{uuid.uuid4().hex[:8]}"
    )
    output = _jobs_dir() / f"{job_id}.out"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"")
    entry = {
        "id": job_id,
        "label": str(label),
        "command": argv,
        "timeout": int(timeout),
        "evidence_kind": str(evidence_kind),
        "status": "queued",
        "created_at": _now(),
        "started_at": None,
        "finished_at": None,
        "returncode": None,
        "pid": None,
        "error": "",
        "output": str(output),
        "evidence": None,
    }
    _write_json(_job_path(job_id), entry)
    threading.Thread(
        target=_run, args=(job_id,), name=f"darkcard-job-{job_id}", daemon=True,
    ).start()
    return job_id


def all() -> list[dict]:
    """Return every recorded job, oldest first."""
    with _LOCK:
        root = _jobs_dir()
        if not root.is_dir():
            return []
        entries = []
        for candidate in root.glob("*.json"):
            entry = _read_json(candidate)
            if isinstance(entry, dict) and entry.get("id"):
                entries.append(entry)
        return sorted(entries, key=lambda item: (
            str(item.get("created_at") or ""), str(item["id"]),
        ))


def get(job_id: str) -> dict | None:
    with _LOCK:
        return _read_entry_unlocked(str(job_id))


def output(job_id: str, tail: int = 2000) -> str:
    """Return captured stdout/stderr, optionally only the last characters."""
    with _LOCK:
        entry = _read_entry_unlocked(str(job_id))
    if entry is None:
        return ""
    try:
        text = Path(str(entry.get("output", ""))).read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-tail:] if isinstance(tail, int) and tail > 0 else text


def cancel(job_id: str) -> bool:
    """Cancel a queued or running job; return False if it is already final."""
    with _LOCK:
        entry = _read_entry_unlocked(str(job_id))
        if entry is None or entry.get("status") not in ("queued", "running"):
            return False
        safe = str(entry["id"])
        _CANCELLED.add(safe)
        _write_locked(safe, {
            "status": "cancelled",
            "finished_at": _now(),
            "error": "cancelled by user",
        })
        proc = _PROCESSES.pop(safe, None)
    if proc is not None:
        _stop_process(proc)
    return True


def _age(entry: dict) -> float | None:
    raw = entry.get("finished_at") or entry.get("created_at")
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return time.time() - moment.timestamp()


def prune() -> None:
    """Drop old finished jobs and their output; never touch active jobs."""
    with _LOCK:
        root = _jobs_dir()
        if not root.is_dir():
            return
        entries = []
        for candidate in root.glob("*.json"):
            entry = _read_json(candidate)
            if isinstance(entry, dict) and entry.get("id"):
                entries.append(entry)
        finished = [entry for entry in entries
                    if entry.get("status") in TERMINAL]
        finished.sort(key=lambda item: (
            str(item.get("finished_at") or item.get("created_at") or ""),
            str(item["id"]),
        ), reverse=True)
        doomed: set[str] = set()
        for index, entry in enumerate(finished):
            age = _age(entry)
            if index >= MAX_JOBS or (age is not None and age > MAX_AGE_SECONDS):
                doomed.add(str(entry["id"]))
        for entry in entries:
            job_id = str(entry["id"])
            if job_id not in doomed:
                continue
            _job_path(job_id).unlink(missing_ok=True)
            try:
                Path(str(entry.get("output", ""))).unlink(missing_ok=True)
            except (OSError, TypeError):
                pass
            _PROCESSES.pop(job_id, None)
            _CANCELLED.discard(job_id)
