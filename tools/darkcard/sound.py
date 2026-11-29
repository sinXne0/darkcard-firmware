#!/usr/bin/env python3
"""Audible, generated UI sounds for DarkCard.

Every cue is a short 48 kHz stereo WAV synthesised with the standard library
and cached under ``$DARKCARD_DATA/sounds``. The physical player keeps one raw
48 kHz stereo ``aplay`` stream open and feeds cues into it, so the ES8389
codec, DAPM route and speaker amplifier stay powered between key presses.
Starting a fresh PCM for each short blip made the first few milliseconds of
the cue disappear while the codec woke up.

Before opening the stream the player forces the card's DAPM speaker pin, DAC
gains and amplifier switch on, then retries the softvol control after the
first PCM open; the ES8389 softvol does not appear until ALSA has opened the
device. If ALSA or the speaker is unavailable the UI keeps working silently.

The cues are short and monotonic field-hardware blips, not chimes or cartoon
effects, but they are mixed loud enough to hear on the Cardputer's tiny
speaker. State lives in ``sound.json`` beside the other DarkCard data and
starts enabled at 90% softvol. Virtual web sessions never open ALSA.
"""

from __future__ import annotations

import atexit
import json
import math
import os
import struct
import subprocess
import threading
import time
import uuid
import wave
from collections import deque
from pathlib import Path

_DEFAULT_DATA = Path.home() / ".local/share/darkcard"
DATA = Path(os.environ.get("DARKCARD_DATA", str(_DEFAULT_DATA)))
STATE_NAME = "sound.json"
SOUND_DIR = "sounds"
# The ES8389 refuses non-native clock coefficients; 48 kHz stereo is the
# format its hardware expects.  Duplicating each sample to both channels keeps
# the cue centred and avoids the mono-only failures seen on direct hw access.
RATE = 48000
CHANNELS = 2
DEFAULT_VOLUME = 90
MIN_VOLUME = 20
MAX_VOLUME = 100
# Peak sample amplitude. Set high enough to be heard on the tiny mono speaker
# even after the short attack/release envelope; softvol still caps the output.
PEAK = 0.5

# A single raw PCM stream is held open with silence. Cue frames are written
# into the same stream, so the ES8389 and I2S DMA never power down between
# key presses. Mixing through a second aplay process would hit `Device busy`.
HOLD_COMMAND = [
    "aplay", "-q", "-D", "default", "-f", "S16_LE", "-r", str(RATE),
    "-c", str(CHANNELS), "-t", "raw", "-",
]
HOLD_CHUNK_SECONDS = 0.05
HOLD_CHUNK = int(RATE * CHANNELS * 2 * HOLD_CHUNK_SECONDS)
SILENCE = b"\x00" * HOLD_CHUNK
HOLD_RETRY_SECONDS = 0.25

# The ES8389 softvol control only appears after the first PCM open, so mixer
# setup has to be retried rather than marked applied after one failure.
# DACL/DACR are the actual playback gain controls (191 = 0 dB, 255 = +32 dB);
# 200 leaves useful headroom without the clipping heard at the maximum.
ROUTE_CONTROLS = (
    ("Speaker", "on"),
    ("DACL", "200"),
    ("DACR", "200"),
)
# The amplifier enable is a boolean control, not a simple control, so it has to
# be addressed with `amixer cset name=` instead of `sset`.
OPTIONAL_ROUTE_CONTROLS = (
    ("Speaker Switch", "on"),
)
ROUTE_RETRY_SECONDS = 0.5
_MASTER_CONTROL = ["amixer", "-q", "-D", "default", "sset", "Master"]
_SWITCH_CONTROL = ["amixer", "-q", "-D", "default", "cset", "name=Speaker Switch"]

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
            value = int(max(-1.0, min(1.0, sample)) * 32767)
            # Duplicate the mono sample to every playback channel.
            frames += struct.pack("<h", value) * CHANNELS
    return bytes(frames)


def _current_format(target: Path) -> bool:
    """Reject cached WAVs written by an older cue format."""
    try:
        with wave.open(str(target), "rb") as wav:
            return (wav.getnchannels() == CHANNELS and
                    wav.getframerate() == RATE and
                    wav.getsampwidth() == 2)
    except (OSError, ValueError, EOFError, wave.Error):
        return False


def ensure(cue: str) -> Path | None:
    """Create a cached WAV if needed; return its path or None on failure."""
    target = wav_path(cue)
    try:
        if target.is_file() and target.stat().st_size > 44 and _current_format(target):
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            with wave.open(str(tmp), "wb") as wav:
                wav.setnchannels(CHANNELS)
                wav.setsampwidth(2)
                wav.setframerate(RATE)
                wav.writeframes(_samples(CUES[cue]))
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
        return target
    except (OSError, ValueError, wave.Error):
        return None


def _cue_frames(cue: str) -> bytes | None:
    """Return raw S16_LE frames from a cached cue, never a stale WAV header."""
    wav_path_value = ensure(cue)
    if wav_path_value is None:
        return None
    try:
        with wave.open(str(wav_path_value), "rb") as wav:
            if not (wav.getnchannels() == CHANNELS and
                    wav.getframerate() == RATE and
                    wav.getsampwidth() == 2):
                return None
            return wav.readframes(wav.getnframes())
    except (OSError, ValueError, EOFError, wave.Error):
        return None


class Sound:
    """Non-blocking cue player shared by the launcher and its tool apps.

    Physical players own one long-lived raw PCM stream. A small daemon thread
    keeps silence flowing and splices queued cues into that same stream, so the
    ES8389 route stays hot and short blips are not lost during codec startup.
    """

    def __init__(self, virtual: bool = False) -> None:
        # Virtual web sessions reuse the launcher code but must never touch the
        # physical ALSA device or mixer, even when running on the card itself.
        self.virtual = bool(virtual)
        self._last: dict[str, float] = {}
        self._volume_applied = False
        self._route_ready = False
        self._route_at = 0.0
        self._lock = threading.RLock()
        self._queue: deque[bytes] = deque()
        self._pending = b""
        self._hold_proc: subprocess.Popen | None = None
        self._hold_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._closed = False
        if not self.virtual:
            atexit.register(self.close)
            self._start_hold()

    def state(self) -> dict:
        return load()

    def set_enabled(self, enabled: bool) -> dict:
        state = save({"enabled": enabled, "volume": load()["volume"]})
        if self.virtual:
            return state
        if state["enabled"]:
            self._start_hold()
        else:
            self._close_hold()
        return state

    def toggle(self) -> dict:
        return self.set_enabled(not load()["enabled"])

    def set_volume(self, volume: int) -> dict:
        state = save({"enabled": load()["enabled"],
                      "volume": max(MIN_VOLUME, min(MAX_VOLUME, int(volume)))})
        self._volume_applied = False
        if not self.virtual:
            self.apply_volume(force=True)
        return state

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
        elif control == "Speaker Switch":
            command = _SWITCH_CONTROL + [value]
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

    def _start_hold(self) -> bool:
        """Open (or reuse) the physical raw PCM stream that carries all cues."""
        if self.virtual or self._closed:
            return False
        with self._lock:
            if not load()["enabled"]:
                return False
            proc = self._hold_proc
            if proc is not None and proc.poll() is None:
                return True
            self.configure_route(force=True)
            if not self._volume_applied:
                self.apply_volume(force=True)
            try:
                proc = subprocess.Popen(
                    HOLD_COMMAND, stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    close_fds=True)
            except (OSError, ValueError):
                return False
            self._hold_proc = proc
            # Opening the PCM creates the ES8389 softvol control. Retry now so
            # the held stream uses the configured volume from the first cue.
            if not self._volume_applied:
                self.apply_volume(force=True)
            if not self._route_ready:
                self.configure_route(force=True)
            if self._hold_thread is None or not self._hold_thread.is_alive():
                self._stop.clear()
                self._hold_thread = threading.Thread(
                    target=self._hold_worker, name="darkcard-audio-hold",
                    daemon=True)
                self._hold_thread.start()
            return True

    def _hold_worker(self) -> None:
        """Keep the PCM fed with silence and splice queued cues into it."""
        while not self._stop.is_set():
            if self._closed:
                return
            if not load()["enabled"]:
                self._close_hold()
                time.sleep(0.1)
                continue
            if not self._start_hold():
                time.sleep(HOLD_RETRY_SECONDS)
                continue
            try:
                with self._lock:
                    if not self._pending and self._queue:
                        self._pending = self._queue.popleft()
                    if self._pending:
                        chunk = self._pending[:HOLD_CHUNK]
                        self._pending = self._pending[len(chunk):]
                    else:
                        chunk = SILENCE
                    proc = self._hold_proc
                if proc is None or proc.poll() is not None:
                    self._close_hold()
                    continue
                if chunk and proc.stdin is not None:
                    proc.stdin.write(chunk)
                    proc.stdin.flush()
            except (AttributeError, BrokenPipeError, OSError, ValueError):
                self._close_hold()
            time.sleep(HOLD_CHUNK_SECONDS)

    def _close_hold(self) -> None:
        """Stop the held PCM stream; safe to call repeatedly."""
        with self._lock:
            proc = self._hold_proc
            self._hold_proc = None
            self._queue.clear()
            self._pending = b""
        if proc is None:
            return
        try:
            if proc.poll() is None:
                if proc.stdin is not None:
                    proc.stdin.close()
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except (OSError, subprocess.SubprocessError):
                    proc.kill()
        except (AttributeError, OSError, ValueError, subprocess.SubprocessError):
            pass

    def close(self) -> None:
        """Release the held stream when a launcher instance shuts down."""
        self._closed = True
        self._stop.set()
        self._close_hold()
        thread = self._hold_thread
        if (thread is not None and thread.is_alive() and
                threading.current_thread() is not thread):
            try:
                thread.join(timeout=1.0)
            except RuntimeError:
                pass

    def test(self, cue: str = "scan") -> tuple[bool, str]:
        """Queue one cue into the held stream and report ALSA startup status."""
        if self.virtual:
            return False, "VIRTUAL SILENT"
        if cue not in CUES:
            return False, "BAD CUE"
        if not load()["enabled"]:
            return False, "SOUND OFF"
        frames = _cue_frames(cue)
        if frames is None:
            return False, "WAV FAILED"
        route_ok = self.configure_route(force=True)
        volume_ok = self.apply_volume(force=True)
        if not self._start_hold():
            return False, "APLAY MISSING"
        with self._lock:
            self._queue.append(frames)
        if not route_ok or not volume_ok:
            # The ES8389 softvol control can appear only after the first PCM
            # open, so retry now instead of reporting a false mixer failure.
            if not volume_ok:
                volume_ok = self.apply_volume(force=True)
            if not route_ok:
                route_ok = self.configure_route(force=True)
            if route_ok and volume_ok:
                return True, "TEST SENT"
            return True, "PLAYED / MIXER RETRY"
        return True, "TEST SENT"

    def play(self, cue: str) -> bool:
        """Queue one cue if enabled and not debounced. Never blocks or raises."""
        if self.virtual:
            return False
        if cue not in CUES:
            return False
        state = load()
        if not state["enabled"]:
            self._close_hold()
            return False
        now = time.monotonic()
        if now - self._last.get(cue, now - 10.0) < DEBOUNCE.get(cue, 0.1):
            return False
        self._last[cue] = now
        frames = _cue_frames(cue)
        if frames is None:
            return False
        if not self._start_hold():
            return False
        with self._lock:
            self._queue.append(frames)
        if not self._volume_applied:
            self.apply_volume(force=True)
        if not self._route_ready:
            self.configure_route(force=True)
        return True
