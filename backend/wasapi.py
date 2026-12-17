"""Pure-Python Windows WASAPI (Core Audio) device enumerator and loopback/capture streamer.

Uses ctypes COM calls into ole32.dll and kernel32.dll with zero third-party packages
and zero compiled .exe binaries (Smart App Control friendly on Windows 11).

Supports:
- Listing all active WASAPI Playback (Render) endpoints (e.g., VoiceMeeter Input,
  VoiceMeeter VAIO3 Input, Hi-Fi Cable Input, VoiceMeeter Aux Input, DACs/Speakers).
- Listing all active WASAPI Recording (Capture) endpoints (microphones, headsets, webcams).
- Streaming real-time WASAPI Loopback (for Game & Discord Chat buses) and WASAPI Capture
  (for Microphone) over Windows Named Pipes directly into FFmpeg with silence keep-alive
  so quiet channels (like silent Discord chat) never stall FFmpeg's audio mixer.
"""

from __future__ import annotations

import ctypes
import logging
import platform
import struct
import threading
import time
import uuid
from typing import Any

IS_WINDOWS = platform.system() == "Windows"
_log = logging.getLogger(__name__)

# Core Audio constants
COINIT_MULTITHREADED = 0x0
CLSCTX_ALL = 0x17
E_RENDER = 0
E_CAPTURE = 1
DEVICE_STATE_ACTIVE = 0x00000001
STGM_READ = 0

AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2
AUDCLNT_S_BUFFER_EMPTY = 0x08890001

WAVE_FORMAT_PCM = 0x0001
WAVE_FORMAT_IEEE_FLOAT = 0x0003
WAVE_FORMAT_EXTENSIBLE = 0xFFFE

# Named pipe constants
PIPE_ACCESS_OUTBOUND = 0x00000002
PIPE_TYPE_BYTE = 0x00000000
PIPE_READMODE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
PIPE_NOWAIT = 0x00000001
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
ERROR_PIPE_CONNECTED = 535
ERROR_PIPE_LISTENING = 536

# Keywords for smart bus ordering and virtual cable detection
VIRTUAL_BUS_KEYWORDS = (
    "voicemeeter",
    "vaio",
    "vaio3",
    "hi-fi cable",
    "hifi cable",
    "vb-audio",
    "cable input",
    "cable output",
    "virtual",
    "stereo mix",
    "sonar",
    "aux",
    "audiotap",
)


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_string(cls, guid_str: str) -> "GUID":
        u = uuid.UUID(guid_str)
        d4 = (ctypes.c_ubyte * 8)(*u.bytes[8:])
        return cls(u.time_low, u.time_mid, u.time_hi_version, d4)

    def to_uuid(self) -> uuid.UUID:
        raw = struct.pack("<IHH", self.Data1, self.Data2, self.Data3) + bytes(self.Data4)
        return uuid.UUID(bytes_le=raw)


class PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", GUID), ("pid", ctypes.c_uint32)]


class PROPVARIANT(ctypes.Structure):
    # 24 bytes on 64-bit Windows, 16 bytes on 32-bit Windows
    _fields_ = [
        ("vt", ctypes.c_uint16),
        ("wReserved1", ctypes.c_uint16),
        ("wReserved2", ctypes.c_uint16),
        ("wReserved3", ctypes.c_uint16),
        ("pwszVal", ctypes.c_void_p),
        ("pad", ctypes.c_uint64),
    ]


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", ctypes.c_uint16),
        ("nChannels", ctypes.c_uint16),
        ("nSamplesPerSec", ctypes.c_uint32),
        ("nAvgBytesPerSec", ctypes.c_uint32),
        ("nBlockAlign", ctypes.c_uint16),
        ("wBitsPerSample", ctypes.c_uint16),
        ("cbSize", ctypes.c_uint16),
    ]


class WAVEFORMATEXTENSIBLE(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("Format", WAVEFORMATEX),
        ("wValidBitsPerSample", ctypes.c_uint16),
        ("dwChannelMask", ctypes.c_uint32),
        ("SubFormat", GUID),
    ]


CLSID_MMDEVICE_ENUMERATOR = GUID.from_string("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
IID_IMMDEVICE_ENUMERATOR = GUID.from_string("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
IID_IAUDIO_CLIENT = GUID.from_string("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
IID_IAUDIO_CAPTURE_CLIENT = GUID.from_string("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
PKEY_DEVICE_FRIENDLY_NAME = PROPERTYKEY(
    GUID.from_string("{A45C254E-DF1C-4EFD-8020-67D146A850E0}"), 14
)
KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = uuid.UUID("{00000003-0000-0010-8000-00AA00389B71}")
KSDATAFORMAT_SUBTYPE_PCM = uuid.UUID("{00000001-0000-0010-8000-00AA00389B71}")


def _configure_kernel32(kernel32: Any) -> None:
    """Set explicit Win32 argtypes and restype on named-pipe kernel32 functions."""
    kernel32.CreateNamedPipeW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    kernel32.CreateNamedPipeW.restype = ctypes.c_void_p

    kernel32.ConnectNamedPipe.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.ConnectNamedPipe.restype = ctypes.c_int

    kernel32.SetNamedPipeHandleState.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_uint32),
    ]
    kernel32.SetNamedPipeHandleState.restype = ctypes.c_int

    kernel32.WriteFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p,
    ]
    kernel32.WriteFile.restype = ctypes.c_int

    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int

    kernel32.CancelIoEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.CancelIoEx.restype = ctypes.c_int


def _vtable_fn(com_ptr: ctypes.c_void_p, index: int, restype: Any, *argtypes: Any):
    vtable = ctypes.cast(com_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    fn_addr = vtable[index]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(fn_addr)


def _com_release(ptr: ctypes.c_void_p | None) -> None:
    if ptr and ptr.value:
        try:
            _vtable_fn(ptr, 2, ctypes.c_ulong)(ptr)
        except Exception:
            pass


def _create_enumerator() -> ctypes.c_void_p:
    ole32 = ctypes.windll.ole32
    enum_ptr = ctypes.c_void_p()
    hr = ole32.CoCreateInstance(
        ctypes.byref(CLSID_MMDEVICE_ENUMERATOR),
        None,
        CLSCTX_ALL,
        ctypes.byref(IID_IMMDEVICE_ENUMERATOR),
        ctypes.byref(enum_ptr),
    )
    if hr != 0 or not enum_ptr.value:
        raise RuntimeError(f"CoCreateInstance(MMDeviceEnumerator) failed: 0x{hr & 0xFFFFFFFF:08X}")
    return enum_ptr


def _get_device_info(dev_ptr: ctypes.c_void_p, flow: str) -> dict[str, Any] | None:
    ole32 = ctypes.windll.ole32
    id_ptr = ctypes.c_wchar_p()
    hr = _vtable_fn(dev_ptr, 5, ctypes.c_long, ctypes.POINTER(ctypes.c_wchar_p))(dev_ptr, ctypes.byref(id_ptr))
    if hr != 0 or not id_ptr.value:
        return None
    dev_id = str(id_ptr.value)
    ole32.CoTaskMemFree(id_ptr)

    prop_ptr = ctypes.c_void_p()
    hr = _vtable_fn(dev_ptr, 4, ctypes.c_long, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p))(
        dev_ptr, STGM_READ, ctypes.byref(prop_ptr)
    )
    name = dev_id
    if hr == 0 and prop_ptr.value:
        pv = PROPVARIANT()
        hr_val = _vtable_fn(
            prop_ptr, 5, ctypes.c_long, ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT)
        )(prop_ptr, ctypes.byref(PKEY_DEVICE_FRIENDLY_NAME), ctypes.byref(pv))
        if hr_val == 0 and pv.vt == 31 and pv.pwszVal:
            name = ctypes.wstring_at(pv.pwszVal)
        ole32.PropVariantClear(ctypes.byref(pv))
        _com_release(prop_ptr)

    low = name.lower()
    is_virtual = any(kw in low for kw in VIRTUAL_BUS_KEYWORDS)
    return {
        "id": dev_id,
        "name": name,
        "flow": flow,  # "render" (playback/loopback) or "capture" (mic)
        "is_virtual": is_virtual,
    }


def list_wasapi_devices() -> dict[str, list[dict[str, Any]]]:
    """Enumerate all active Windows WASAPI Render (playback/virtual buses) and Capture (mic) endpoints."""
    if not IS_WINDOWS:
        return {"render": [], "capture": []}

    render_list: list[dict[str, Any]] = []
    capture_list: list[dict[str, Any]] = []

    ole32 = ctypes.windll.ole32
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None

    hr_co = int(ole32.CoInitializeEx(None, COINIT_MULTITHREADED))
    co_initialized = hr_co in (0, 1)

    enum_ptr: ctypes.c_void_p | None = None
    try:
        enum_ptr = _create_enumerator()
        for flow_const, flow_name, target in (
            (E_RENDER, "render", render_list),
            (E_CAPTURE, "capture", capture_list),
        ):
            default_id = ""
            try:
                def_ptr = ctypes.c_void_p()
                hr_def = _vtable_fn(
                    enum_ptr, 4, ctypes.c_long, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
                )(enum_ptr, flow_const, 0, ctypes.byref(def_ptr))
                if hr_def == 0 and def_ptr.value:
                    def_info = _get_device_info(def_ptr, flow_name)
                    if def_info:
                        default_id = str(def_info.get("id") or "")
                    _com_release(def_ptr)
            except Exception:
                default_id = ""

            coll_ptr = ctypes.c_void_p()
            hr = _vtable_fn(
                enum_ptr,
                3,
                ctypes.c_long,
                ctypes.c_int,
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_void_p),
            )(enum_ptr, flow_const, DEVICE_STATE_ACTIVE, ctypes.byref(coll_ptr))
            if hr != 0 or not coll_ptr.value:
                continue

            count = ctypes.c_uint32(0)
            _vtable_fn(coll_ptr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_uint32))(coll_ptr, ctypes.byref(count))

            for idx in range(count.value):
                dev_ptr = ctypes.c_void_p()
                hr_item = _vtable_fn(
                    coll_ptr, 4, ctypes.c_long, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)
                )(coll_ptr, idx, ctypes.byref(dev_ptr))
                if hr_item == 0 and dev_ptr.value:
                    info = _get_device_info(dev_ptr, flow_name)
                    if info:
                        info["is_default"] = bool(default_id and info.get("id") == default_id)
                        target.append(info)
                    _com_release(dev_ptr)
            _com_release(coll_ptr)
    except Exception:
        return {"render": [], "capture": []}
    finally:
        _com_release(enum_ptr)
        if co_initialized:
            try:
                ole32.CoUninitialize()
            except Exception:
                pass

    # Sort virtual buses (VoiceMeeter, VAIO3, Hi-Fi Cable, Aux) to the top of render list
    render_list.sort(key=lambda d: (not d["is_virtual"], d["name"].lower()))
    # Sort physical microphones ahead of virtual cable outputs in capture list
    capture_list.sort(key=lambda d: (d["is_virtual"], d["name"].lower()))
    return {"render": render_list, "capture": capture_list}


def classify_wasapi_for_channels(
    wasapi: dict[str, list[dict[str, Any]]],
    dshow_fallback: list[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Build clean device lists for the 3 ClipDeck audio channels: Game, Discord Chat, and Mic."""
    render = list(wasapi.get("render", []))
    capture = list(wasapi.get("capture", []))

    # Build mic list: physical capture devices first (exclude virtual cable outputs unless user toggles Show All)
    mics = [d for d in capture if not d["is_virtual"]]
    if not mics and capture:
        mics = list(capture)

    virtual_captures = [d for d in capture if d["is_virtual"]]

    # If WASAPI returned nothing (e.g., non-Windows or restricted env), fall back to dshow names
    if not render and not capture and dshow_fallback:
        for name in dshow_fallback:
            low = name.lower()
            is_virt = any(kw in low for kw in VIRTUAL_BUS_KEYWORDS)
            entry = {"id": f"dshow:{name}", "name": name, "flow": "dshow", "is_virtual": is_virt}
            if is_virt:
                render.append(entry)
            else:
                mics.append(entry)
                capture.append(entry)

    # Game & Chat prefer render (loopback) endpoints; fall back to virtual capture endpoints if no render match exists
    game_chat = render if render else virtual_captures

    all_devices = render + capture
    return {
        "game": list(game_chat),
        "chat": list(game_chat),
        "mic": mics,
        "all": all_devices,
    }


def _detect_pcm_format(wfx_ptr: ctypes.c_void_p) -> tuple[str, int, int, int]:
    """Inspect WAVEFORMATEX / WAVEFORMATEXTENSIBLE -> (ffmpeg_fmt, sample_rate, channels, block_align)."""
    wfx = ctypes.cast(wfx_ptr, ctypes.POINTER(WAVEFORMATEX)).contents
    rate = int(wfx.nSamplesPerSec)
    channels = int(wfx.nChannels)
    bits = int(wfx.wBitsPerSample)
    if not (8000 <= rate <= 384000):
        rate = 48000
    if not (1 <= channels <= 16):
        channels = 2
    tag = int(wfx.wFormatTag)

    is_float = tag == WAVE_FORMAT_IEEE_FLOAT
    if tag == WAVE_FORMAT_EXTENSIBLE:
        ext = ctypes.cast(wfx_ptr, ctypes.POINTER(WAVEFORMATEXTENSIBLE)).contents
        sub = ext.SubFormat.to_uuid()
        is_float = sub == KSDATAFORMAT_SUBTYPE_IEEE_FLOAT

    if is_float and bits == 64:
        fmt, sample_bytes = "f64le", 8
    elif is_float and bits == 32:
        fmt, sample_bytes = "f32le", 4
    elif bits == 8:
        fmt, sample_bytes = "u8", 1
    elif bits == 16:
        fmt, sample_bytes = "s16le", 2
    elif bits == 24:
        fmt, sample_bytes = "s24le", 3
    elif bits == 32:
        fmt, sample_bytes = "s32le", 4
    else:
        fmt, sample_bytes = "f32le", 4
    block_align = channels * sample_bytes
    return fmt, rate, channels, block_align


class WasapiPipeStream:
    """Streams a single WASAPI Render (loopback) or Capture (mic) device into a Windows Named Pipe for FFmpeg."""

    def __init__(self, device_id: str, loopback: bool, label: str = "audio") -> None:
        self.device_id = device_id
        self.loopback = loopback
        self.label = label
        self.pipe_name = rf"\\.\pipe\clipdeck_{label}_{uuid.uuid4().hex[:10]}"

        self.ffmpeg_fmt = "f32le"
        self.sample_rate = 48000
        self.channels = 2
        self.block_align = 8

        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._handle_lock = threading.Lock()
        self._error: str = ""
        self._thread: threading.Thread | None = None
        self._pipe_handle: int | None = None

    @property
    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop_event.is_set())

    def start(self) -> tuple[bool, str]:
        """Initialize WASAPI device & named pipe; returns once pipe is ready for FFmpeg to connect."""
        if not IS_WINDOWS:
            return False, "WASAPI capture is only available on Windows."
        self._thread = threading.Thread(
            target=self._run, name=f"ClipDeckWASAPI-{self.label}", daemon=True
        )
        self._thread.start()
        if not self._ready_event.wait(timeout=4.0):
            self.stop()
            return False, f"Timed out initializing WASAPI device ({self.label})."
        if self._error:
            self.stop()
            return False, self._error
        return True, ""

    def signal_stop(self) -> None:
        """Non-blocking stop signal + CancelIoEx to unblock pending pipe I/O immediately."""
        self._stop_event.set()
        if sys.platform == "win32":
            with self._handle_lock:
                h = self._pipe_handle
                if h is not None and h != INVALID_HANDLE_VALUE:
                    try:
                        k32 = ctypes.windll.kernel32
                        k32.CancelIoEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
                        k32.CancelIoEx.restype = ctypes.c_int
                        k32.CancelIoEx(ctypes.c_void_p(h), None)
                    except Exception:
                        pass

    def stop(self) -> None:
        self.signal_stop()
        deadline = time.monotonic() + 2.5
        while self._thread and self._thread.is_alive() and time.monotonic() < deadline:
            self.signal_stop()
            self._thread.join(timeout=0.05)

    def _run(self) -> None:
        ole32 = ctypes.windll.ole32
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _configure_kernel32(kernel32)

        hr_co = int(ole32.CoInitializeEx(None, COINIT_MULTITHREADED))
        co_initialized = hr_co in (0, 1)

        enum_ptr = dev_ptr = client_ptr = cap_ptr = None
        wfx_ptr = ctypes.c_void_p()
        started_audio = False

        try:
            enum_ptr = _create_enumerator()
            dev_ptr = ctypes.c_void_p()
            hr = _vtable_fn(
                enum_ptr, 5, ctypes.c_long, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p)
            )(enum_ptr, self.device_id, ctypes.byref(dev_ptr))
            if hr != 0 or not dev_ptr.value:
                raise RuntimeError(f"Audio device not found or disconnected ({self.label}).")

            dev_state = ctypes.c_uint32(0)
            hr_st = _vtable_fn(dev_ptr, 6, ctypes.c_long, ctypes.POINTER(ctypes.c_uint32))(
                dev_ptr, ctypes.byref(dev_state)
            )
            if hr_st == 0 and dev_state.value != DEVICE_STATE_ACTIVE:
                raise RuntimeError(f"Audio device is not active/connected ({self.label}, state={dev_state.value}).")

            client_ptr = ctypes.c_void_p()
            hr = _vtable_fn(
                dev_ptr,
                3,
                ctypes.c_long,
                ctypes.POINTER(GUID),
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            )(dev_ptr, ctypes.byref(IID_IAUDIO_CLIENT), CLSCTX_ALL, None, ctypes.byref(client_ptr))
            if hr != 0 or not client_ptr.value:
                raise RuntimeError(f"Failed to activate IAudioClient ({self.label}).")

            hr = _vtable_fn(client_ptr, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(
                client_ptr, ctypes.byref(wfx_ptr)
            )
            if hr != 0 or not wfx_ptr.value:
                raise RuntimeError(f"GetMixFormat failed ({self.label}).")

            self.ffmpeg_fmt, self.sample_rate, self.channels, self.block_align = _detect_pcm_format(wfx_ptr)

            # 200ms shared buffer (in 100-nanosecond units: 2,000,000 = 200ms)
            stream_flags = AUDCLNT_STREAMFLAGS_LOOPBACK if self.loopback else 0
            hr = _vtable_fn(
                client_ptr,
                3,
                ctypes.c_long,
                ctypes.c_int,
                ctypes.c_uint32,
                ctypes.c_int64,
                ctypes.c_int64,
                ctypes.c_void_p,
                ctypes.c_void_p,
            )(client_ptr, AUDCLNT_SHAREMODE_SHARED, stream_flags, 2000000, 0, wfx_ptr, None)
            if hr != 0:
                raise RuntimeError(f"IAudioClient::Initialize failed ({self.label}): 0x{hr & 0xFFFFFFFF:08X}")

            cap_ptr = ctypes.c_void_p()
            hr = _vtable_fn(
                client_ptr, 14, ctypes.c_long, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)
            )(client_ptr, ctypes.byref(IID_IAUDIO_CAPTURE_CLIENT), ctypes.byref(cap_ptr))
            if hr != 0 or not cap_ptr.value:
                raise RuntimeError(f"GetService(IAudioCaptureClient) failed ({self.label}).")

            # Create outbound named pipe in PIPE_NOWAIT mode so ConnectNamedPipe never blocks stop()
            handle = kernel32.CreateNamedPipeW(
                self.pipe_name,
                PIPE_ACCESS_OUTBOUND,
                PIPE_TYPE_BYTE | PIPE_NOWAIT,
                1,
                max(1048576, int(self.sample_rate * self.block_align * 2)),
                0,
                0,
                None,
            )
            if not handle or handle == INVALID_HANDLE_VALUE:
                raise RuntimeError(f"CreateNamedPipeW failed ({self.label}).")
            with self._handle_lock:
                self._pipe_handle = handle

            # Signal caller that pipe is ready and format is known
            self._ready_event.set()

            # Poll ConnectNamedPipe in non-blocking mode so stop() returns in <150ms without leaking
            if self._stop_event.is_set():
                return
            connected = False
            while not self._stop_event.is_set():
                ok = kernel32.ConnectNamedPipe(ctypes.c_void_p(handle), None)
                if ok:
                    connected = True
                    break
                err = ctypes.get_last_error()
                if err == ERROR_PIPE_CONNECTED:
                    connected = True
                    break
                if err == ERROR_PIPE_LISTENING:
                    time.sleep(0.01)
                    continue
                self._error = f"ConnectNamedPipe failed ({self.label}): {err}"
                _log.warning(self._error)
                return

            if not connected or self._stop_event.is_set():
                return

            # Switch pipe back to blocking mode for reliable full-buffer writes
            wait_mode = ctypes.c_uint32(PIPE_READMODE_BYTE | PIPE_WAIT)
            ok_state = kernel32.SetNamedPipeHandleState(
                ctypes.c_void_p(handle),
                ctypes.byref(wait_mode),
                None,
                None,
            )
            if not ok_state:
                err_code = ctypes.get_last_error()
                self._error = f"SetNamedPipeHandleState failed ({self.label}): {err_code}"
                _log.warning(self._error)
                return

            hr = _vtable_fn(client_ptr, 10, ctypes.c_long)(client_ptr)
            if hr != 0:
                self._error = f"IAudioClient::Start failed ({self.label}): 0x{hr & 0xFFFFFFFF:08X}"
                _log.warning(self._error)
                return
            started_audio = True

            get_next_packet = _vtable_fn(cap_ptr, 5, ctypes.c_long, ctypes.POINTER(ctypes.c_uint32))
            get_buffer = _vtable_fn(
                cap_ptr,
                3,
                ctypes.c_long,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.c_void_p,
                ctypes.c_void_p,
            )
            release_buffer = _vtable_fn(cap_ptr, 4, ctypes.c_long, ctypes.c_uint32)

            winmm = None
            timer_set = False
            try:
                winmm = ctypes.WinDLL("winmm")
                if winmm.timeBeginPeriod(1) == 0:
                    timer_set = True
            except Exception:
                timer_set = False

            written_var = ctypes.c_uint32(0)
            last_emit_t = time.perf_counter()
            idle_threshold_sec = 0.025
            silence_step_frames = max(1, int(self.sample_rate * 0.01))
            max_silence_frames = max(silence_step_frames, int(self.sample_rate * 0.04))

            def _write_all(buf: bytes) -> bool:
                mv = memoryview(buf)
                total = len(buf)
                off = 0
                while off < total and not self._stop_event.is_set():
                    rem = bytes(mv[off:]) if off else buf
                    ok_w = kernel32.WriteFile(
                        ctypes.c_void_p(handle),
                        rem,
                        total - off,
                        ctypes.byref(written_var),
                        None,
                    )
                    if not ok_w or written_var.value == 0:
                        return False
                    off += int(written_var.value)
                return True

            try:
                while not self._stop_event.is_set():
                    packet_frames = ctypes.c_uint32(0)
                    hr = get_next_packet(cap_ptr, ctypes.byref(packet_frames))
                    if hr != 0:
                        self._error = f"WASAPI GetNextPacketSize failed ({self.label}): 0x{hr & 0xFFFFFFFF:08X}"
                        _log.warning(self._error)
                        break

                    got_any = False
                    pipe_broken = False
                    while packet_frames.value > 0 and not self._stop_event.is_set():
                        got_any = True
                        data_ptr = ctypes.c_void_p()
                        num_frames = ctypes.c_uint32(0)
                        flags = ctypes.c_uint32(0)
                        hr_buf = get_buffer(
                            cap_ptr,
                            ctypes.byref(data_ptr),
                            ctypes.byref(num_frames),
                            ctypes.byref(flags),
                            None,
                            None,
                        )
                        if hr_buf == AUDCLNT_S_BUFFER_EMPTY:
                            break
                        if hr_buf < 0:
                            self._error = f"WASAPI GetBuffer failed ({self.label}): 0x{hr_buf & 0xFFFFFFFF:08X}"
                            _log.warning(self._error)
                            return
                        frames_count = int(num_frames.value)
                        nbytes = frames_count * self.block_align
                        if nbytes > 0:
                            if (flags.value & AUDCLNT_BUFFERFLAGS_SILENT) or not data_ptr.value:
                                chunk = bytes(nbytes)
                            else:
                                chunk = ctypes.string_at(data_ptr.value, nbytes)
                        else:
                            chunk = b""
                        # Release WASAPI buffer IMMEDIATELY before blocking WriteFile so OS audio ring never overflows
                        release_buffer(cap_ptr, num_frames.value)

                        if chunk:
                            if not _write_all(chunk):
                                pipe_broken = True
                                break
                            last_emit_t = time.perf_counter()

                        packet_frames.value = 0
                        hr_next = get_next_packet(cap_ptr, ctypes.byref(packet_frames))
                        if hr_next < 0:
                            self._error = f"WASAPI GetNextPacketSize failed ({self.label}): 0x{hr_next & 0xFFFFFFFF:08X}"
                            _log.warning(self._error)
                            return

                    if pipe_broken:
                        return

                    if not got_any:
                        # Idle-timeout silence pacing: never inject silence into live audio, and never starve amix
                        now = time.perf_counter()
                        idle_sec = now - last_emit_t
                        if idle_sec >= idle_threshold_sec:
                            silent_frames = min(max(silence_step_frames, int(idle_sec * self.sample_rate)), max_silence_frames)
                            silent_bytes = silent_frames * self.block_align
                            if silent_bytes > 0:
                                if not _write_all(bytes(silent_bytes)):
                                    return
                                last_emit_t += silent_frames / self.sample_rate
                                if now - last_emit_t > 1.0:
                                    last_emit_t = now
                        time.sleep(0.008)
            finally:
                if timer_set and winmm is not None:
                    try:
                        winmm.timeEndPeriod(1)
                    except Exception:
                        pass

        except Exception as exc:
            self._error = str(exc)
            self._ready_event.set()
        finally:
            if started_audio and client_ptr and client_ptr.value:
                try:
                    _vtable_fn(client_ptr, 11, ctypes.c_long)(client_ptr)
                except Exception:
                    pass
            if wfx_ptr.value:
                ole32.CoTaskMemFree(wfx_ptr)
            _com_release(cap_ptr)
            _com_release(client_ptr)
            _com_release(dev_ptr)
            _com_release(enum_ptr)
            if co_initialized:
                try:
                    ole32.CoUninitialize()
                except Exception:
                    pass
            with self._handle_lock:
                h = self._pipe_handle
                self._pipe_handle = None
            if h is not None and h != INVALID_HANDLE_VALUE:
                try:
                    kernel32.CloseHandle(ctypes.c_void_p(h))
                except Exception:
                    pass
