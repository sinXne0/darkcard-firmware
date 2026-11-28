#!/usr/bin/env python3
"""Quiet, generated UI sounds for DarkCard.

Every cue is a short WAV synthesised with the standard library and cached under
``$DARKCARD_DATA/sounds``.  Playback is fire-and-forget through ALSA's
``aplay``. Before each cue the player also forces the card's DAPM speaker pin
and DAC volumes on, and retries the softvol control after the first PCM open;
the ES8389 softvol does not exist until ALSA has opened the device. If ALSA or
the speaker is unavailable the UI keeps working silently.

The cues are deliberately short, low and monotonic: field-hardware blips, not
chimes or cartoon effects.  State lives in ``sound.json`` beside the other
DarkCard data and is enabled at a low 55% softvol by default.
"""

from __future__ import annotations

import json
import math
import os
import struct
import subprocess
import time
import uuid
import wave
from collections import deque
from pathlib import Path

_DEFAULT_DATA = Path.home() / ".local/share/darkcard"
DATA = Path(os.environ.get("DARKCARD_DATA", str(_DEFAULT_DATA)))
STATE_NAME = "sound.json"
SOUND_DIR = "sounds"
RATE = 22050
DEFAULT_VOLUME = 55
MIN_VOLUME = 20
MAX_VOLUME = 80
# Peak sample amplitude. The tones stay quiet even before the softvol control.
PEAK = 0.16

# The ES8389 softvol control only appears after the first PCM open, so mixer
# setup has to be retried rather than marked applied after one failure.
ROUTE_CONTROLS = (
    ("Speaker", "on"),
    ("DACL Playback Volume", "255"),
    ("DACR Playback Volume", "255"),
)
OPTIONAL_ROUTE_CONTROLS = (
    ("Speaker Switch", "on"),
)
ROUTE_RETRY_SECONDS = 0.5
_MASTER_CONTROL = ["amixer", "-q", "-D", "default", "sset", "Master"]

# Each cue is a short list of (start_hz, end_hz, seconds, level) segments.
# A zero-frequency segment is a pause between notes. Everything is generated
# deterministically so installs and tests get byte-identical WAVs.
CUES: dict[str, list[tuple[float, float, float, float]]] = {
    "nav": [(620, 620, 0.035, 1.0)],
    "select": [(520, 760, 0.060, 1.0)],
    "back": [(440, 320, 0.055, 0.9)],
    "error": [(240, 190, 0.090, 1.0), (0, 0, 0.015, 0.0),
              (190, 170, 0.080, 0.8)],
    "pin": [(330, 220, 0.070, 1.0), (0, 0, 0.015, 0.0),
            (220, 150, 0.100, 0.8)],
    "scan": [(660, 660, 0.035, 0.8), (0, 0, 0.020, 0.0),
             (820, 820, 0.035, 0.9), (0, 0, 0.020, 0.0),
             (990, 990, 0.050, 1.0)],
    "done": [(660, 660, 0.045, 0.8), (0, 0, 0.020, 0.0),
             (990, 990, 0.070, 1.0)],
    "capture": [(520, 520, 0.055, 0.9), (0, 0, 0.020, 0.0),
                (780, 780, 0.070, 1.0)],
    "capture_done": [(880, 880, 0.055, 0.9), (0, 0, 0.020, 0.0),
                     (1180, 1180, 0.085, 1.0)],
    "ota": [(440, 440, 0.060, 0.8), (0, 0, 0.015, 0.0),
            (660, 660, 0.060, 0.9), (0, 0, 0.015, 0.0),
            (880, 880, 0.100, 1.0)],
    "boot": [(294, 330, 0.090, 0.7), (0, 0, 0.020, 0.0),
             (440, 392, 0.110, 0.9)],
}

# Repeated navigation keys must not turn into a machine-gun burst. Longer cues
# have a larger natural gap; all values are in seconds.
DEBOUNCE: dict[str, float] = {
    "nav": 0.045, "select": 0.060, "back": 0.060, "error": 0.200,
    "pin": 0.250, "scan": 0.250, "done": 0.250, "capture": 0.300,
    "capture_done": 0.400, "ota": 1.000, "boot": 1.000,
}


def _data() -> Path:
    """Honour DARKCARD_DATA changes made after this module was imported."""
    global DATA
    value = os.environ.get("DARKCARD_DATA")
    if value is not None:
        candidate = Path(value)
        if candidate != DATA:
            DATA = candidate
    return DATA


def path() -> Path:
    return _data() / STATE_NAME


def sounds_dir() -> Path:
    return _data() / SOUND_DIR


def wav_path(cue: str) -> Path:
    if cue not in CUES:
        raise ValueError(f"unknown sound cue: {cue}")
    return sounds_dir() / f"{cue}.wav"


def load() -> dict:
    """Read sound settings, filling defaults for new or partial records."""
    state = {"enabled": True, "volume": DEFAULT_VOLUME}
    try:
        raw = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return state
    if not isinstance(raw, dict):
        return state
    state["enabled"] = bool(raw.get("enabled", True))
    try:
        state["volume"] = max(MIN_VOLUME, min(MAX_VOLUME,
                                              int(raw.get("volume", DEFAULT_VOLUME))))
    except (TypeError, ValueError):
        pass
    return state


def save(state: dict) -> dict:
    """Atomically persist sound settings with owner-only permissions."""
    clean = {
        "enabled": bool(state.get("enabled", True)),
        "volume": max(MIN_VOLUME, min(MAX_VOLUME,
                                      int(state.get("volume", DEFAULT_VOLUME)))),
    }
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(clean, indent=2, sort_keys=True) + "\n",
                       encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return clean


def _samples(segments: list[tuple[float, float, float, float]]) -> bytes:
    frames = bytearray()
    phase = 0.0
    for start, end, seconds, level in segments:
        count = max(1, int(RATE * seconds))
        for i in range(count):
            pos = i / count
            freq = start + (end - start) * pos
            if freq > 0:
                phase += 2.0 * math.pi * freq / RATE
                attack = min(1.0, i / (RATE * 0.006))
                release = (1.0 - pos) ** 1.6
                value = (math.sin(phase) * 0.86 + math.sin(2 * phase) * 0.14)
                sample = value * attack * release * level * PEAK
            else:
                sample = 0.0
            frames += struct.pack("<h", int(max(-1.0, min(1.0, sample)) * 32767))
    return bytes(frames)


def ensure(cue: str) -> Path | None:
    """Create a cached WAV if needed; return its path or None on failure."""
    target = wav_path(cue)
    try:
        if target.is_file() and target.stat().st_size > 44:
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            with wave.open(str(tmp), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(RATE)
                wav.writeframes(_samples(CUES[cue]))
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
        return target
    except (OSError, ValueError, wave.Error):
        return None


class Sound:
    """Non-blocking cue player shared by the launcher and its tool apps."""

    def __init__(self, virtual: bool = False) -> None:
        # Virtual web sessions reuse the launcher code but must never touch the
        # physical ALSA device or mixer, even when running on the card itself.
        self.virtual = bool(virtual)
        self._last: dict[str, float] = {}
        self._children: deque = deque()
        self._volume_applied = False
        self._route_ready = False
        self._route_at = 0.0

    def state(self) -> dict:
        return load()

    def set_enabled(self, enabled: bool) -> dict:
        state = load()
        state["enabled"] = bool(enabled)
        return save(state)

    def toggle(self) -> dict:
        return self.set_enabled(not load()["enabled"])

    def set_volume(self, volume: int) -> dict:
        state = load()
        state["volume"] = max(MIN_VOLUME, min(MAX_VOLUME, int(volume)))
        self._volume_applied = False
        return save(state)

    def _run(self, command: list[str], timeout: float) -> subprocess.CompletedProcess | None:
        """Run a short ALSA helper; failures never reach the launcher."""
        try:
            return subprocess.run(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, timeout=timeout, check=False)
        except (OSError, subprocess.SubprocessError):
            return None

    def _set_control(self, control: str, value: str) -> bool:
        if control == "Master":
            command = _MASTER_CONTROL + [value]
        else:
            command = ["amixer", "-q", "-D", "default", "sset", control, value]
        result = self._run(command, 2.0)
        return result is not None and result.returncode == 0

    def configure_route(self, force: bool = False) -> bool:
        """Enable the speaker pin and undo any muted ES8389 DAC defaults."""
        if self.virtual:
            return False
        now = time.monotonic()
        if self._route_ready:
            return True
        if not force and now - self._route_at < ROUTE_RETRY_SECONDS:
            return False
        self._route_at = now
        ok = True
        for control, value in ROUTE_CONTROLS:
            # Call every control; a failed one must not skip the rest.
            ok = self._set_control(control, value) and ok
        for control, value in OPTIONAL_ROUTE_CONTROLS:
            self._set_control(control, value)
        if ok:
            self._route_ready = True
        return ok

    def apply_volume(self, force: bool = False) -> bool:
        """Best-effort softvol setup for the ES8389 default PCM."""
        if self.virtual:
            return False
        if self._volume_applied and not force:
            return True
        ok = self._set_control("Master", f"{load()['volume']}%")
        # Only remember success: the softvol control appears on first PCM open.
        self._volume_applied = ok
        return ok

    def test(self, cue: str = "scan") -> tuple[bool, str]:
        """Synchronously play one cue and report what ALSA accepted."""
        if self.virtual:
            return False, "VIRTUAL SILENT"
        if cue not in CUES:
            return False, "BAD CUE"
        if not load()["enabled"]:
            return False, "SOUND OFF"
        wav = ensure(cue)
        if wav is None:
            return False, "WAV FAILED"
        route_ok = self.configure_route(force=True)
        volume_ok = self.apply_volume(force=True)
        result = self._run(["aplay", "-q", "-D", "default", str(wav)], 6.0)
        if result is None:
            return False, "APLAY MISSING"
        if result.returncode not in (0, None):
            detail = (result.stderr or result.stdout or b"")
            if isinstance(detail, str):
                lines = detail.strip().splitlines()
            else:
                lines = detail.decode("utf-8", "replace").strip().splitlines()
            return False, (lines[-1][:36] if lines else "APLAY FAILED")
        if not route_ok or not volume_ok:
            # The ES8389 softvol control can appear only after this first PCM
            # open, so retry now instead of reporting a false mixer failure.
            if not volume_ok:
                volume_ok = self.apply_volume(force=True)
            if not route_ok:
                route_ok = self.configure_route(force=True)
            if route_ok and volume_ok:
                return True, "TEST SENT"
            return True, "PLAYED / MIXER RETRY"
        return True, "TEST SENT"

    def _reap(self) -> None:
        while self._children:
            child = self._children[0]
            poll = getattr(child, "poll", None)
            if poll is None or poll() is None:
                return
            self._children.popleft()

    def play(self, cue: str) -> bool:
        """Play one cue if enabled and not debounced. Never blocks or raises."""
        if self.virtual:
            return False
        if cue not in CUES:
            return False
        state = load()
        if not state["enabled"]:
            return False
        now = time.monotonic()
        if now - self._last.get(cue, now - 10.0) < DEBOUNCE.get(cue, 0.1):
            return False
        self._last[cue] = now
        self._reap()
        wav = ensure(cue)
        if wav is None:
            return False
        self.configure_route()
        self.apply_volume()
        command = ["aplay", "-q", "-D", "default", str(wav)]
        try:
            self._children.append(subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, close_fds=True))
        except (OSError, ValueError):
            return False
        # Opening the PCM creates the ES8389 softvol control. Retry immediately
        # so the next cue (and the SOUND test) uses the configured volume.
        if not self._volume_applied:
            self.apply_volume(force=True)
        if not self._route_ready:
            self.configure_route()
        return True
