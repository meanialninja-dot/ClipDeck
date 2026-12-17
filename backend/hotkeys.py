"""Native Windows global hotkeys and active window detection via ctypes (zero third-party deps)."""

from __future__ import annotations

import array
import ctypes
import io
import math
import platform
import threading
import time
import wave
from typing import Callable

IS_WINDOWS = platform.system() == "Windows"

# Windows RegisterHotKey modifiers
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

# Common virtual key codes
VK_MAP: dict[str, int] = {
    **{f"F{i}": 0x70 + (i - 1) for i in range(1, 25)},
    **{chr(c): c for c in range(ord("A"), ord("Z") + 1)},
    **{str(i): 0x30 + i for i in range(10)},
    **{f"NUM{i}": 0x60 + i for i in range(10)},
    **{f"NUMPAD{i}": 0x60 + i for i in range(10)},
    "SPACE": 0x20,
    "INSERT": 0x2D,
    "DELETE": 0x2E,
    "HOME": 0x24,
    "END": 0x23,
    "PAGEUP": 0x21,
    "PAGEDOWN": 0x22,
    "PAUSE": 0x13,
    "PRINTSCREEN": 0x2C,
    "UP": 0x26,
    "DOWN": 0x28,
    "LEFT": 0x25,
    "RIGHT": 0x27,
    "ESC": 0x1B,
    "ESCAPE": 0x1B,
    "TAB": 0x09,
    "ENTER": 0x0D,
    "RETURN": 0x0D,
    "BACKSPACE": 0x08,
    "`": 0xC0,
    "-": 0xBD,
    "=": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    "/": 0xBF,
}

# Keys that are safe to register without a Ctrl/Alt/Shift/Win modifier
BARE_ALLOWED_KEYS: set[str] = {
    *{f"F{i}" for i in range(1, 25)},
    "PAUSE",
    "INSERT",
    "HOME",
    "END",
    "PAGEUP",
    "PAGEDOWN",
    "PRINTSCREEN",
}


def parse_hotkey(combo: str) -> tuple[int, int] | None:
    """Parse strings like 'Alt+F10' or 'Ctrl+Shift+S' into (modifiers, vk_code)."""
    if not combo:
        return None
    parts = [p.strip().upper() for p in combo.split("+") if p.strip()]
    if not parts:
        return None

    mods = MOD_NOREPEAT
    has_modifier = False
    vk: int | None = None
    key_name: str | None = None
    for part in parts:
        if part in ("ALT", "MENU"):
            mods |= MOD_ALT
            has_modifier = True
        elif part in ("CTRL", "CONTROL"):
            mods |= MOD_CONTROL
            has_modifier = True
        elif part == "SHIFT":
            mods |= MOD_SHIFT
            has_modifier = True
        elif part in ("WIN", "SUPER", "META"):
            mods |= MOD_WIN
            has_modifier = True
        elif part in VK_MAP:
            if vk is not None:
                return None
            vk = VK_MAP[part]
            key_name = part
        else:
            return None

    if vk is None or key_name is None:
        return None
    if not has_modifier and key_name not in BARE_ALLOWED_KEYS:
        return None
    return mods, vk


def get_active_window_title() -> str:
    """Return the foreground window title on Windows to auto-tag clips by game/app."""
    if not IS_WINDOWS:
        return "Desktop"
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return "Desktop"
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return "Desktop"
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return "Desktop"
        # Clean up common browser or game suffix noise
        if "ClipDeck" in title:
            return "Desktop"
        # Take the main game/app title segment if separated by " - "
        _doc_first_apps = {
            "google chrome", "microsoft edge", "mozilla firefox", "brave",
            "opera", "vivaldi", "visual studio code", "notepad", "notepad++",
            "discord", "steam", "vlc media player", "file explorer",
        }
        if " - " in title:
            segments = [s.strip() for s in title.split(" - ") if s.strip()]
            if segments:
                if segments[-1].lower() in _doc_first_apps:
                    return segments[-1][:48]
                return segments[0][:48]
        return title[:48]
    except Exception:
        return "Desktop"


def _synthesize_cue_wav(kind: str = "save", style: str = "soft_chime", volume: float = 0.25) -> bytes:
    """Generate a gentle 16-bit mono 44100Hz PCM WAV in memory with smooth raised-cosine envelopes."""
    style_key = str(style or "soft_chime").strip().lower()
    if style_key == "off":
        return b""

    try:
        raw_vol = float(volume)
        vol = max(0.0, min(1.0, raw_vol)) if math.isfinite(raw_vol) else 0.25
    except (TypeError, ValueError):
        vol = 0.25
    if vol <= 0.0:
        return b""

    kind_key = str(kind or "save").strip().lower()
    # Notes are tuples of (frequencies_hz, duration_sec, gap_after_sec, decay_rate)
    patterns: dict[str, dict[str, list[tuple[tuple[float, ...], float, float, float]]]] = {
        "soft_chime": {
            "save": [((523.25, 659.25), 0.11, 0.015, 4.5), ((783.99, 1046.50), 0.19, 0.0, 5.0)],
            "start": [((440.00, 554.37), 0.09, 0.015, 4.5), ((659.25, 880.00), 0.15, 0.0, 5.0)],
            "stop": [((659.25, 783.99), 0.09, 0.015, 4.5), ((440.00, 523.25), 0.16, 0.0, 5.0)],
        },
        "subtle_pop": {
            "save": [((420.0,), 0.055, 0.018, 12.0), ((540.0,), 0.050, 0.0, 14.0)],
            "start": [((420.0,), 0.055, 0.0, 13.0)],
            "stop": [((340.0,), 0.060, 0.0, 13.0)],
        },
        "double_ding": {
            "save": [((659.25, 1318.51), 0.11, 0.025, 6.0), ((987.77, 1975.53), 0.18, 0.0, 6.5)],
            "start": [((587.33, 1174.66), 0.09, 0.020, 6.0), ((880.00, 1760.00), 0.14, 0.0, 6.5)],
            "stop": [((880.00, 1760.00), 0.09, 0.020, 6.0), ((587.33, 1174.66), 0.15, 0.0, 6.5)],
        },
        "retro_blip": {
            "save": [((587.33,), 0.070, 0.014, 3.0), ((880.00,), 0.095, 0.0, 3.5)],
            "start": [((523.25,), 0.065, 0.014, 3.0), ((783.99,), 0.085, 0.0, 3.5)],
            "stop": [((783.99,), 0.065, 0.014, 3.0), ((523.25,), 0.095, 0.0, 3.5)],
        },
    }

    style_map = patterns.get(style_key, patterns["soft_chime"])
    notes = style_map.get(kind_key, style_map["save"])

    sample_rate = 44100
    peak_amp = vol * 0.45 * 32767.0
    pcm = array.array("h")

    for freqs, dur_sec, gap_sec, decay in notes:
        n_samples = max(1, int(sample_rate * dur_sec))
        fade_in = max(1, min(int(sample_rate * 0.012), n_samples // 3))
        fade_out = max(1, min(int(sample_rate * 0.035), n_samples // 2))
        two_pi_over_sr = (2.0 * math.pi) / sample_rate

        # For bell-like double_ding, weight the upper octave harmonic gently
        if style_key == "double_ding" and len(freqs) == 2:
            weights = (0.78, 0.22)
        else:
            w = 1.0 / len(freqs)
            weights = tuple(w for _ in freqs)

        for i in range(n_samples):
            if i < fade_in:
                env = 0.5 * (1.0 - math.cos(math.pi * i / fade_in))
            elif i >= n_samples - fade_out:
                env = 0.5 * (1.0 - math.cos(math.pi * (n_samples - 1 - i) / fade_out))
            else:
                env = 1.0

            if decay > 0.0:
                env *= math.exp(-decay * (i / sample_rate))

            val = 0.0
            for f_hz, weight in zip(freqs, weights):
                val += weight * math.sin(two_pi_over_sr * f_hz * i)

            sample = int(max(-32767, min(32767, round(val * env * peak_amp))))
            pcm.append(sample)

        if gap_sec > 0.0:
            gap_samples = int(sample_rate * gap_sec)
            if gap_samples > 0:
                pcm.extend([0] * gap_samples)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def play_cue_sound(kind: str = "save", style: str = "soft_chime", volume: float = 0.25) -> None:
    """Play a soft, non-blocking in-memory PCM WAV cue on Windows via winsound.PlaySound."""
    if not IS_WINDOWS:
        return
    if str(style or "").strip().lower() == "off":
        return
    try:
        vol_val = float(volume)
        if not math.isfinite(vol_val) or vol_val <= 0.0:
            return
    except (TypeError, ValueError):
        return

    def _play() -> None:
        try:
            import winsound

            wav_bytes = _synthesize_cue_wav(kind=kind, style=style, volume=volume)
            if wav_bytes:
                winsound.PlaySound(wav_bytes, winsound.SND_MEMORY | winsound.SND_NODEFAULT)
        except Exception:
            pass

    threading.Thread(target=_play, daemon=True).start()


class GlobalHotkeyManager:
    """Registers Windows system-wide hotkeys on a dedicated Win32 message loop thread."""

    def __init__(self) -> None:
        self._callbacks: dict[int, Callable[[], None]] = {}
        self._bindings: dict[int, str] = {}
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready_event = threading.Event()
        self._last_fire: dict[int, float] = {}
        self._stop_event: threading.Event | None = None
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self.registration_status: dict[str, bool] = {}

    def get_registration_status(self) -> dict[str, bool]:
        """Return a thread-safe snapshot of hotkey registration status."""
        with self._lock:
            return dict(self.registration_status)

    def set_registration_status(self, key: str, ok: bool) -> None:
        """Thread-safely record a hotkey registration status entry."""
        with self._lock:
            self.registration_status[key] = bool(ok)

    def start(self, bindings: dict[str, Callable[[], None]]) -> None:
        """Start listening for a dict of {hotkey_string: callback}."""
        with self._lifecycle_lock:
            self._stop_unlocked()
            if not IS_WINDOWS:
                return

            with self._lock:
                self._callbacks.clear()
                self._bindings.clear()
                self.registration_status.clear()
                self._last_fire.clear()
                self._ready_event.clear()
                for idx, (combo, cb) in enumerate(bindings.items(), start=1):
                    self._callbacks[idx] = cb
                    self._bindings[idx] = combo
                stop_event = threading.Event()
                self._stop_event = stop_event

            self._thread = threading.Thread(
                target=self._run_loop, args=(stop_event,), name="ClipDeckHotkeys", daemon=True
            )
            self._thread.start()
            self._ready_event.wait(timeout=2.0)

    def stop(self) -> None:
        with self._lifecycle_lock:
            self._stop_unlocked()

    def _stop_unlocked(self) -> None:
        if not IS_WINDOWS:
            return
        with self._lock:
            if self._stop_event is not None:
                self._stop_event.set()
            tid = self._thread_id
        if tid:
            try:
                from ctypes import wintypes
                user32 = ctypes.windll.user32
                user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
                user32.PostThreadMessageW.restype = wintypes.BOOL
                user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
        self._thread_id = None

    def _run_loop(self, stop_event: threading.Event) -> None:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        class MSG(ctypes.Structure):
            _fields_ = [
                ("hwnd", ctypes.c_void_p),
                ("message", ctypes.c_uint),
                ("wParam", ctypes.c_size_t),
                ("lParam", ctypes.c_ssize_t),
                ("time", ctypes.c_uint),
                ("pt", POINT),
            ]

        msg = MSG()
        registered_ids: list[int] = []
        try:
            # Force Win32 message queue creation before exposing thread_id so PostThreadMessageW never fails
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
            with self._lock:
                self._thread_id = int(kernel32.GetCurrentThreadId())
                bindings_snapshot = list(self._bindings.items())

            for hk_id, combo in bindings_snapshot:
                parsed = parse_hotkey(combo)
                if not parsed:
                    with self._lock:
                        self.registration_status[combo] = False
                    continue
                mods, vk = parsed
                ok = bool(user32.RegisterHotKey(None, hk_id, mods, vk))
                with self._lock:
                    self.registration_status[combo] = ok
                if ok:
                    registered_ids.append(hk_id)

            self._ready_event.set()
            while not stop_event.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                if msg.message == WM_HOTKEY:
                    hk_id = int(msg.wParam)
                    now = time.monotonic()
                    with self._lock:
                        if now - self._last_fire.get(hk_id, 0.0) < 0.4:
                            continue
                        self._last_fire[hk_id] = now
                        cb = self._callbacks.get(hk_id)
                    if cb:
                        threading.Thread(target=cb, daemon=True).start()
        finally:
            self._ready_event.set()
            for hk_id in registered_ids:
                try:
                    user32.UnregisterHotKey(None, hk_id)
                except Exception:
                    pass
