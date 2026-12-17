"""Multi-threaded local HTTP server with Range-request video streaming and REST API for ClipDeck."""

from __future__ import annotations

import json
import math
import mimetypes
import os
import platform
import re
import shutil
import sys
import subprocess
import threading
import time
import urllib.parse
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .config import (
    ALLOWED_EXPORT_PRESETS,
    APP_NAME,
    APP_VERSION,
    ConfigManager,
    find_binary,
    probe_ffmpeg_capabilities,
)
from .hotkeys import GlobalHotkeyManager, parse_hotkey, play_cue_sound
from .library import SUPPORTED_VIDEO_EXTS, ClipLibrary
from .media import MediaProcessor
from .recorder import ClipRecorder, get_audio_channel_devices


def _parse_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off", ""):
            return False
    return default

UI_DIR = Path(__file__).resolve().parent.parent / "ui"
ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"

BUFFER_RESTART_KEYS = {
    "replay_seconds",
    "segment_seconds",
    "fps",
    "resolution",
    "video_bitrate_kbps",
    "audio_bitrate_kbps",
    "encoder",
    "encoder_preset",
    "capture_backend",
    "zero_copy_gpu",
    "low_priority_capture",
    "draw_mouse",
    "capture_audio",
    "game_audio_device",
    "chat_audio_device",
    "mic_audio_device",
    "game_audio_volume",
    "chat_audio_volume",
    "mic_audio_volume",
    "mic_voice_boost",
    "duck_game_on_mic",
    "display_index",
}


class ClipDeckHTTPServer(ThreadingHTTPServer):
    """HTTP server that prevents silent dual-binding of port 18420 on Windows."""

    allow_reuse_address = platform.system() != "Windows"


class ClipDeckApp:
    """Core application state shared across HTTP handler threads."""

    def __init__(self, config_path: Path | None = None, db_path: Path | None = None) -> None:
        self.config = ConfigManager(config_path=config_path)
        self.ffmpeg_path = find_binary("ffmpeg")
        self.ffprobe_path = find_binary("ffprobe")
        self.capabilities = probe_ffmpeg_capabilities(self.ffmpeg_path)
        self.media = MediaProcessor(
            self.ffmpeg_path,
            self.ffprobe_path,
            recommended_encoder=str(self.capabilities.get("recommended_encoder", "libx264")),
        )
        self.library = ClipLibrary(db_path=db_path)
        self.recorder = ClipRecorder(self.config, self.library, self.media, self.capabilities)
        self.hotkeys = GlobalHotkeyManager()
        self.shutdown_requested = threading.Event()
        self._clip_locks_guard = threading.Lock()
        self._clip_locks: dict[str, threading.Lock] = {}
        self._path_alloc_lock = threading.Lock()

        self.sync_library()
        self.apply_hotkeys()
        if self.config.get("auto_start_buffer", False) and self.capabilities.get("available"):
            threading.Thread(
                target=self._auto_start_buffer_with_retry,
                name="ClipDeckAutoStartBuffer",
                daemon=True,
            ).start()

    def _auto_start_buffer_with_retry(self, max_wait_seconds: float = 45.0) -> None:
        """Start the replay buffer on boot, waiting briefly for Windows WASAPI / virtual audio buses to initialize."""
        deadline = time.monotonic() + max_wait_seconds
        audio_keys = (
            ("game_audio_device", "game_audio_device_name"),
            ("chat_audio_device", "chat_audio_device_name"),
            ("mic_audio_device", "mic_audio_device_name"),
        )
        while not self.shutdown_requested.is_set():
            if self.config.get("capture_audio", True) and platform.system() == "Windows" and time.monotonic() < deadline:
                audio = get_audio_channel_devices(self.ffmpeg_path)
                all_devs = audio.get("all") or []
                if not all_devs:
                    self.shutdown_requested.wait(timeout=2.0)
                    continue
                active_ids = {str(d.get("id") or "") for d in all_devs if d.get("id")}
                active_names = {str(d.get("name") or "").strip().lower() for d in all_devs if d.get("name")}
                missing_configured = False
                for id_key, name_key in audio_keys:
                    dev_id = str(self.config.get(id_key, "")).strip()
                    saved_name = str(self.config.get(name_key, "")).strip().lower()
                    if not dev_id or dev_id.startswith("dshow:"):
                        continue
                    if dev_id not in active_ids and (not saved_name or saved_name not in active_names):
                        missing_configured = True
                        break
                if missing_configured:
                    self.shutdown_requested.wait(timeout=2.0)
                    continue
            res = self.recorder.start_buffer()
            if res.get("ok") or time.monotonic() >= deadline:
                return
            self.shutdown_requested.wait(timeout=3.0)

    def get_clip_lock(self, clip_id: str) -> threading.Lock:
        with self._clip_locks_guard:
            lock = self._clip_locks.get(clip_id)
            if lock is None:
                lock = threading.Lock()
                self._clip_locks[clip_id] = lock
            return lock

    def allocate_unique_path(self, candidate: Path) -> Path:
        with self._path_alloc_lock:
            out = candidate
            idx = 1
            while out.exists():
                out = candidate.with_name(f"{candidate.stem}_{idx}{candidate.suffix}")
                idx += 1
            return out

    def sync_library(self) -> dict[str, int]:
        clips_dir = Path(self.config.get("clips_dir"))
        return self.library.sync_folder(clips_dir, self.media.probe)

    def get_hotkey_status(self) -> dict[str, bool]:
        """Thread-safe snapshot of global hotkey registration status."""
        getter = getattr(self.hotkeys, "get_registration_status", None)
        if callable(getter):
            return getter()
        return dict(self.hotkeys.registration_status)

    def apply_hotkeys(self) -> None:
        bindings: dict[str, Any] = {}
        hk_save = str(self.config.get("hotkey_save_replay", "Alt+F10")).strip()
        hk_rec = str(self.config.get("hotkey_toggle_record", "Alt+F9")).strip()
        duplicate_rec = False
        if hk_save:
            bindings[hk_save] = self.recorder.save_replay
        if hk_rec:
            parsed_save = parse_hotkey(hk_save) if hk_save else None
            parsed_rec = parse_hotkey(hk_rec)
            same_combo = (
                (parsed_save is not None and parsed_rec is not None and parsed_save == parsed_rec)
                or (hk_save and hk_save.lower() == hk_rec.lower())
            )
            if same_combo:
                duplicate_rec = True
            else:
                bindings[hk_rec] = self.recorder.toggle_manual_recording
        self.hotkeys.start(bindings)
        if duplicate_rec:
            self.hotkeys.set_registration_status(f"{hk_rec} (duplicate)", False)

    @staticmethod
    def create_desktop_shortcut() -> dict[str, Any]:
        """Create a Windows Desktop shortcut (ClipDeck.lnk) pointing to pythonw.exe + ClipDeck.pyw."""
        if platform.system() != "Windows":
            return {"ok": False, "error": "Desktop shortcut creation is only supported on Windows."}
        app_dir = UI_DIR.parent.resolve()
        launcher = app_dir / "ClipDeck.pyw"
        icon_path = app_dir / "assets" / "ClipDeck.ico"

        def _py_ver_key(path_obj: Path) -> tuple[int, int]:
            m = re.search(r"Python(\d)(\d+)", path_obj.parent.name, re.IGNORECASE)
            if m:
                return (int(m.group(1)), int(m.group(2)))
            return (0, 0)

        py_exe_str = sys.executable
        py_exe = Path(py_exe_str)
        if "windowsapps" in py_exe_str.lower():
            target: str | None = None
            which_pyw = shutil.which("pythonw")
            if which_pyw and "windowsapps" not in which_pyw.lower() and Path(which_pyw).is_file():
                target = which_pyw

            if not target:
                local_app_data = os.environ.get("LOCALAPPDATA", "")
                candidate_paths: list[Path] = []
                if local_app_data:
                    py_local_root = Path(local_app_data) / "Programs" / "Python"
                    if py_local_root.is_dir():
                        candidate_paths.extend(sorted(py_local_root.glob("Python*/pythonw.exe"), key=_py_ver_key, reverse=True))
                        candidate_paths.append(py_local_root / "Launcher" / "pyw.exe")
                pf_root = Path(r"C:\Program Files")
                if pf_root.is_dir():
                    candidate_paths.extend(sorted(pf_root.glob("Python*/pythonw.exe"), key=_py_ver_key, reverse=True))
                candidate_paths.append(Path(r"C:\Windows\pyw.exe"))
                for cand in candidate_paths:
                    if "windowsapps" not in str(cand).lower() and cand.is_file():
                        target = str(cand)
                        break

            if not target:
                local_app_data = os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
                target = str(Path(local_app_data) / "Microsoft" / "WindowsApps" / "pythonw.exe")
        else:
            pyw_candidate = py_exe.parent / "pythonw.exe"
            if pyw_candidate.is_file():
                target = str(pyw_candidate)
            else:
                found_pyw = None
                for cand_name in ("pyw", "pythonw"):
                    w = shutil.which(cand_name)
                    if w and "windowsapps" not in w.lower() and Path(w).is_file():
                        found_pyw = w
                        break
                target = str(found_pyw) if found_pyw else str(py_exe)

        env = dict(os.environ)
        env["CLIPDECK_PYW"] = target
        env["CLIPDECK_LAUNCHER"] = str(launcher)
        env["CLIPDECK_DIR"] = str(app_dir)
        env["CLIPDECK_ICON"] = str(icon_path) if icon_path.is_file() else ""

        aumid_cs = (
            "using System; using System.Runtime.InteropServices; "
            "public static class ClipDeckLnkAumid { "
            "[StructLayout(LayoutKind.Sequential, Pack=4)] public struct PROPERTYKEY { public Guid fmtid; public uint pid; } "
            "[StructLayout(LayoutKind.Explicit)] public struct PROPVARIANT { [FieldOffset(0)] public ushort vt; [FieldOffset(8)] public IntPtr pwszVal; } "
            "[ComImport, Guid(\"0000010b-0000-0000-C000-000000000046\"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)] "
            "public interface IPersistFile { void GetClassID(out Guid pClassID); [PreserveSig] int IsDirty(); void Load([MarshalAs(UnmanagedType.LPWStr)] string pszFileName, uint dwMode); void Save([MarshalAs(UnmanagedType.LPWStr)] string pszFileName, [MarshalAs(UnmanagedType.Bool)] bool fRemember); void SaveCompleted([MarshalAs(UnmanagedType.LPWStr)] string pszFileName); void GetCurFile([MarshalAs(UnmanagedType.LPWStr)] out string ppszFileName); } "
            "[ComImport, Guid(\"886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99\"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)] "
            "public interface IPropertyStore { uint GetCount(out uint cProps); uint GetAt(uint iProp, out PROPERTYKEY pkey); uint GetValue(ref PROPERTYKEY key, out PROPVARIANT pv); uint SetValue(ref PROPERTYKEY key, ref PROPVARIANT pv); uint Commit(); } "
            "[ComImport, Guid(\"00021401-0000-0000-C000-000000000046\")] public class CShellLink {} "
            "public static void Stamp(string lnkPath, string aumid) { "
            "  var sl = new CShellLink(); var pf = (IPersistFile)sl; pf.Load(lnkPath, 2); "
            "  var ps = (IPropertyStore)sl; "
            "  var key = new PROPERTYKEY { fmtid = new Guid(\"9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3\"), pid = 5 }; "
            "  var pv = new PROPVARIANT { vt = 31, pwszVal = Marshal.StringToCoTaskMemUni(aumid) }; "
            "  try { ps.SetValue(ref key, ref pv); ps.Commit(); pf.Save(lnkPath, true); } "
            "  finally { Marshal.FreeCoTaskMem(pv.pwszVal); Marshal.ReleaseComObject(sl); } "
            "} }"
        )

        ps_script = (
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
            "$ErrorActionPreference='Stop';"
            f"$AumidCs=@'\n{aumid_cs}\n'@;"
            "try { Add-Type -TypeDefinition $AumidCs -ErrorAction SilentlyContinue } catch {};"
            "$Shell=New-Object -ComObject WScript.Shell;"
            "$Desktop=[Environment]::GetFolderPath('Desktop');"
            "$Programs=[Environment]::GetFolderPath('Programs');"
            "$Targets=@((Join-Path $Desktop 'ClipDeck.lnk'));"
            "if ($Programs) { $Targets += (Join-Path $Programs 'ClipDeck.lnk') };"
            "foreach ($Lnk in $Targets) {"
            "  $Sc=$Shell.CreateShortcut($Lnk);"
            "  $Sc.TargetPath=$env:CLIPDECK_PYW;"
            "  $Sc.Arguments=[char]34 + $env:CLIPDECK_LAUNCHER + [char]34;"
            "  $Sc.WorkingDirectory=$env:CLIPDECK_DIR;"
            "  $Sc.Description='ClipDeck - Instant Replay & Clip Studio';"
            "  if ($env:CLIPDECK_ICON) { $Sc.IconLocation=$env:CLIPDECK_ICON + ',0' };"
            "  $Sc.Save();"
            "  try { [ClipDeckLnkAumid]::Stamp($Lnk, 'ClipDeck.DesktopApp') } catch {};"
            "  if (-not (Test-Path -LiteralPath $Lnk)) { throw ('Shortcut file was not created: ' + $Lnk) };"
            "}"
            "Write-Output ($Targets -join '|')"
        )
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
            if res.returncode != 0:
                return {"ok": False, "error": (res.stderr or "Failed to create desktop shortcut.").strip()[:240]}
            raw_paths = [p.strip() for p in (res.stdout or "").strip().split("|") if p.strip()]
            lnk_path = raw_paths[0] if raw_paths else ""
            start_menu_path = raw_paths[1] if len(raw_paths) > 1 else ""
            msg = f"Desktop & Start Menu shortcuts created at {lnk_path}" if start_menu_path else f"Desktop shortcut created at {lnk_path}"
            return {"ok": True, "path": lnk_path, "start_menu_path": start_menu_path, "message": msg}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def run_diagnostics(self) -> dict[str, Any]:
        """Run a quick non-destructive health check of FFmpeg, GPU encoder, folders, and WASAPI buses."""
        clips_dir = Path(self.config.get("clips_dir"))
        writable = False
        try:
            clips_dir.mkdir(parents=True, exist_ok=True)
            probe_file = clips_dir / ".clipdeck_write_test"
            probe_file.write_text("ok", encoding="utf-8")
            probe_file.unlink(missing_ok=True)
            writable = True
        except Exception:
            writable = False

        audio = get_audio_channel_devices(self.ffmpeg_path)
        virtual_buses = [d for d in audio["game"] if d.get("is_virtual")]
        checks = [
            {"name": "FFmpeg binary", "ok": bool(self.ffmpeg_path), "detail": self.capabilities.get("version") or "Not found"},
            {"name": "FFprobe binary", "ok": bool(self.ffprobe_path), "detail": self.ffprobe_path or "Not found"},
            {"name": "Hardware GPU Encoder", "ok": self.capabilities.get("recommended_encoder") != "libx264", "detail": str(self.capabilities.get("recommended_encoder"))},
            {"name": "Desktop Duplication (ddagrab)", "ok": bool(self.capabilities.get("supports_ddagrab")), "detail": "Available" if self.capabilities.get("supports_ddagrab") else "Fallback to gdigrab"},
            {"name": "D3D11 Zero-Copy Support", "ok": bool(self.capabilities.get("supports_d3d11va")), "detail": "Available" if self.capabilities.get("supports_d3d11va") else "Software copy path"},
            {"name": "Clips Folder Writable", "ok": writable, "detail": str(clips_dir)},
            {"name": "WASAPI Playback / Virtual Buses", "ok": len(audio["game"]) > 0, "detail": f"{len(audio['game'])} playback ({len(virtual_buses)} virtual cables)"},
            {"name": "WASAPI Microphone Inputs", "ok": len(audio["mic"]) > 0, "detail": f"{len(audio['mic'])} detected"},
        ]
        return {"ok": all(c["ok"] for c in checks[:2]) and writable, "checks": checks}

    def shutdown(self) -> None:
        self.hotkeys.stop()
        self.recorder.shutdown()


def make_handler(app: ClipDeckApp):
    class ClipDeckHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _allowed_origin(self) -> str | None:
            origin = str(self.headers.get("Origin") or "").strip()
            if not origin:
                return None
            port = self.server.server_address[1]
            if origin in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
                return origin
            return None

        def _check_security_boundary(self, mutating: bool = False) -> bool:
            """Enforce loopback Host (anti-DNS-rebinding) and same-origin Origin (anti-CSRF)."""
            host = str(self.headers.get("Host") or "").strip().lower()
            port = self.server.server_address[1]
            if host and host not in (
                f"127.0.0.1:{port}",
                f"localhost:{port}",
                "127.0.0.1",
                "localhost",
            ):
                self.close_connection = True
                self._send_json({"ok": False, "error": "Forbidden host header."}, HTTPStatus.FORBIDDEN)
                return False
            origin = str(self.headers.get("Origin") or "").strip()
            if mutating and origin and not self._allowed_origin():
                self.close_connection = True
                self._send_json({"ok": False, "error": "Cross-origin requests are not allowed."}, HTTPStatus.FORBIDDEN)
                return False
            return True

        def _send_security_headers(self, is_html: bool = False) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            if is_html:
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; "
                    "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                    "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
                )

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers(is_html=False)
            allowed = self._allowed_origin()
            if allowed:
                self.send_header("Access-Control-Allow-Origin", allowed)
                self.send_header("Vary", "Origin")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _read_json(self) -> dict[str, Any] | None:
            if "chunked" in str(self.headers.get("Transfer-Encoding", "")).lower():
                self.close_connection = True
                self._send_json({"ok": False, "error": "Chunked transfer encoding is not supported."}, HTTPStatus.BAD_REQUEST)
                return None
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except (TypeError, ValueError):
                self.close_connection = True
                self._send_json({"ok": False, "error": "Invalid Content-Length header."}, HTTPStatus.BAD_REQUEST)
                return None
            if length < 0:
                self.close_connection = True
                self._send_json({"ok": False, "error": "Invalid Content-Length header."}, HTTPStatus.BAD_REQUEST)
                return None
            if length > 1_048_576:
                self.close_connection = True
                self._send_json({"ok": False, "error": "Request body exceeds 1 MB limit."}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return None
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json({"ok": False, "error": "Malformed JSON request body."}, HTTPStatus.BAD_REQUEST)
                return None
            if not isinstance(parsed, dict):
                self._send_json({"ok": False, "error": "JSON request body must be an object."}, HTTPStatus.BAD_REQUEST)
                return None
            return parsed

        def _serve_file(self, file_path: Path, content_type: str | None = None, cache_control: str = "no-cache") -> None:
            if not file_path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "File not found")
                return
            ctype = content_type or mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
            data = file_path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache_control)
            self._send_security_headers(is_html=ctype.startswith("text/html"))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _stream_video(self, file_path: Path, head_only: bool = False) -> None:
            if not file_path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "Clip file missing")
                return

            stat = file_path.stat()
            file_size = stat.st_size
            etag = f'"{file_size}-{int(stat.st_mtime)}"'
            ext_mime = {".mp4": "video/mp4", ".webm": "video/webm", ".mkv": "video/x-matroska", ".mov": "video/quicktime", ".avi": "video/x-msvideo"}
            ctype = ext_mime.get(file_path.suffix.lower()) or mimetypes.guess_type(str(file_path))[0] or "video/mp4"
            range_header = self.headers.get("Range")

            # Cap open-ended Range requests to 2MB so rapid editor seeks never clog server threads
            max_open_chunk = 2 * 1024 * 1024
            start = 0
            end = file_size - 1
            status = HTTPStatus.OK

            if range_header:
                m = re.match(r"bytes=(\d*)-(\d*)$", range_header.strip())
                if m:
                    s_str, e_str = m.groups()
                    invalid = False
                    if not s_str and not e_str:
                        invalid = True
                    elif not s_str and e_str:
                        suffix = int(e_str)
                        if suffix <= 0 or file_size == 0:
                            invalid = True
                        else:
                            start = max(0, file_size - suffix)
                            end = file_size - 1
                    else:
                        start = int(s_str)
                        if e_str:
                            end = min(int(e_str), file_size - 1)
                        else:
                            end = min(start + max_open_chunk - 1, file_size - 1)
                    if invalid or file_size == 0 or start >= file_size or end < start:
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.send_header("Content-Range", f"bytes */{file_size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    status = HTTPStatus.PARTIAL_CONTENT

            chunk_len = max(0, end - start + 1) if file_size > 0 else 0
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("ETag", etag)
            self.send_header("Content-Length", str(chunk_len))
            if status == HTTPStatus.PARTIAL_CONTENT:
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            self.end_headers()
            if head_only or chunk_len == 0:
                return

            try:
                with file_path.open("rb") as f:
                    f.seek(start)
                    remaining = chunk_len
                    while remaining > 0:
                        buf = f.read(min(524288, remaining))
                        if not buf:
                            self.close_connection = True
                            break
                        self.wfile.write(buf)
                        remaining -= len(buf)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                self.close_connection = True

        def do_OPTIONS(self) -> None:
            if not self._check_security_boundary(mutating=True):
                return
            self.send_response(HTTPStatus.NO_CONTENT)
            self._send_security_headers(is_html=False)
            allowed = self._allowed_origin()
            if allowed:
                self.send_header("Access-Control-Allow-Origin", allowed)
                self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def do_HEAD(self) -> None:
            self.do_GET()

        def do_GET(self) -> None:
            if not self._check_security_boundary(mutating=False):
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/api/status":
                self._send_json({
                    "app": APP_NAME,
                    "version": APP_VERSION,
                    "platform": platform.system(),
                    "capabilities": app.capabilities,
                    "recorder": app.recorder.status(),
                    "stats": app.library.get_stats(),
                    "hotkeys": app.get_hotkey_status(),
                })
                return

            if path == "/api/shortcut":
                self._send_json({"ok": False, "error": "Use POST /api/shortcut."}, HTTPStatus.METHOD_NOT_ALLOWED)
                return

            if path == "/api/settings":
                audio_groups = get_audio_channel_devices(app.ffmpeg_path)
                self._send_json({
                    "settings": app.config.data,
                    "capabilities": app.capabilities,
                    "hotkeys": app.get_hotkey_status(),
                    "game_audio_devices": audio_groups["game"],
                    "chat_audio_devices": audio_groups["chat"],
                    "mic_audio_devices": audio_groups["mic"],
                    "all_audio_devices": audio_groups["all"],
                })
                return

            if path == "/api/diagnostics":
                self._send_json(app.run_diagnostics())
                return

            if path == "/api/library":
                clips = app.library.list_clips(
                    search=qs.get("search", [""])[0],
                    game=qs.get("game", [""])[0],
                    category=qs.get("category", [""])[0],
                    favorite_only=qs.get("favorite", ["0"])[0] in ("1", "true"),
                    sort_by=qs.get("sort", ["newest"])[0],
                )
                self._send_json({
                    "clips": clips,
                    "games": app.library.get_games(),
                    "stats": app.library.get_stats(),
                })
                return

            m_clip = re.match(r"^/api/clips/([a-f0-9]+)(?:/(stream|thumbnail|filmstrip))?$", path)
            if m_clip:
                clip_id, action = m_clip.groups()
                clip = app.library.get_clip(clip_id)
                if not clip:
                    self._send_json({"error": "Clip not found"}, 404)
                    return
                clip_path = Path(clip["file_path"])
                if action is None:
                    self._send_json(clip)
                    return
                if action == "stream":
                    self._stream_video(clip_path, head_only=(self.command == "HEAD"))
                    return
                if action == "thumbnail":
                    thumb = app.media.ensure_thumbnail(clip_id, clip_path, clip.get("duration", 0.0))
                    if thumb:
                        self._serve_file(thumb, "image/jpeg", "public, max-age=3600")
                    else:
                        self.send_error(HTTPStatus.NOT_FOUND, "Thumbnail unavailable")
                    return
                if action == "filmstrip":
                    strip = app.media.ensure_filmstrip(clip_id, clip_path, clip.get("duration", 0.0))
                    if strip:
                        self._serve_file(strip, "image/jpeg", "public, max-age=3600")
                    else:
                        self.send_error(HTTPStatus.NOT_FOUND, "Filmstrip unavailable")
                    return

            if path == "/favicon.ico":
                self._serve_file(ASSETS_DIR / "ClipDeck.ico", "image/x-icon", "public, max-age=86400")
                return

            if path == "/assets/icon-192.png":
                self._serve_file(ASSETS_DIR / "icon-192.png", "image/png", "public, max-age=86400")
                return

            if path == "/assets/icon-512.png":
                self._serve_file(ASSETS_DIR / "icon-512.png", "image/png", "public, max-age=86400")
                return

            if path == "/manifest.webmanifest":
                manifest = {
                    "name": APP_NAME,
                    "short_name": APP_NAME,
                    "description": "Instant Replay & Clip Studio",
                    "start_url": "/",
                    "display": "standalone",
                    "background_color": "#0b0e14",
                    "theme_color": "#0b0e14",
                    "icons": [
                        {"src": "/assets/icon-192.png", "sizes": "192x192", "type": "image/png"},
                        {"src": "/assets/icon-512.png", "sizes": "512x512", "type": "image/png"},
                        {"src": "/favicon.ico", "sizes": "256x256 128x128 64x64 48x48 32x32 16x16", "type": "image/x-icon"},
                    ],
                }
                raw_manifest = json.dumps(manifest).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/manifest+json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw_manifest)))
                self.send_header("Cache-Control", "public, max-age=3600")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(raw_manifest)
                return

            if path == "/" or path == "":
                self._serve_file(UI_DIR / "index.html", "text/html; charset=utf-8")
                return

            rel = urllib.parse.unquote(path).lstrip("/")
            try:
                static_target = (UI_DIR / rel).resolve()
                if static_target.is_relative_to(UI_DIR.resolve()) and static_target.is_file():
                    self._serve_file(static_target)
                    return
            except (OSError, ValueError):
                pass

            self.send_error(HTTPStatus.NOT_FOUND, "Not found")

        def do_POST(self) -> None:
            if not self._check_security_boundary(mutating=True):
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            body = self._read_json()
            if body is None:
                return

            if path == "/api/shutdown":
                self._send_json({"ok": True, "message": "Shutting down ClipDeck."})
                try:
                    self.wfile.flush()
                except OSError:
                    pass
                threading.Timer(0.15, app.shutdown_requested.set).start()
                return

            if path == "/api/shortcut":
                self._send_json(app.create_desktop_shortcut())
                return

            if path == "/api/sound/test":
                kind = str(body.get("kind", "save") or "save").strip()
                style = body.get("style")
                if style is None:
                    style = body.get("sound_cue_style", body.get("sound_style"))
                if style is None:
                    style = app.config.get("sound_cue_style", "soft_chime")
                else:
                    style = str(style).strip()
                raw_vol = body.get("volume")
                if raw_vol is None:
                    raw_vol = body.get("sound_cue_volume", body.get("sound_volume"))
                if raw_vol is None:
                    raw_vol = app.config.get("sound_cue_volume", 0.25)
                try:
                    fvol = float(raw_vol)
                    if not math.isfinite(fvol):
                        self._send_json({"ok": False, "error": "Invalid numeric parameter."}, 400)
                        return
                    volume = max(0.0, min(1.0, fvol))
                except (TypeError, ValueError):
                    self._send_json({"ok": False, "error": "Invalid numeric parameter."}, 400)
                    return
                play_cue_sound(kind=kind, style=style, volume=volume)
                self._send_json({"ok": True, "kind": kind, "style": style, "volume": volume})
                return

            if path == "/api/settings/reset":
                reset_fn = getattr(app.config, "reset_defaults", None)
                if callable(reset_fn):
                    updated = reset_fn()
                else:
                    from .config import DEFAULT_CONFIG, get_default_clips_dir
                    defaults = dict(DEFAULT_CONFIG)
                    defaults["clips_dir"] = str(get_default_clips_dir())
                    updated = app.config.update(defaults)
                app.apply_hotkeys()
                app.sync_library()
                restarted = bool(getattr(app.recorder, "restart_buffer_if_running", lambda: False)())
                self._send_json({
                    "ok": True,
                    "settings": updated,
                    "hotkeys": app.get_hotkey_status(),
                    "buffer_restarted": restarted,
                })
                return

            if path == "/api/settings":
                before = {k: app.config.get(k) for k in BUFFER_RESTART_KEYS}
                payload = dict(body)
                audio_id_keys = (
                    ("game_audio_device", "game_audio_device_name"),
                    ("chat_audio_device", "chat_audio_device_name"),
                    ("mic_audio_device", "mic_audio_device_name"),
                )
                if any(k in payload for k, _ in audio_id_keys):
                    audio_groups = get_audio_channel_devices(app.ffmpeg_path)
                    id_to_name = {
                        str(d.get("id", "")): str(d.get("name", ""))
                        for d in audio_groups.get("all", [])
                        if d.get("id")
                    }
                    for id_key, name_key in audio_id_keys:
                        if id_key in payload and name_key not in payload and isinstance(payload.get(id_key), str):
                            dev_id = payload[id_key].strip()
                            if not dev_id:
                                payload[name_key] = ""
                            elif dev_id in id_to_name:
                                payload[name_key] = id_to_name[dev_id]
                            elif dev_id != str(app.config.get(id_key, "")).strip():
                                payload[name_key] = ""
                updated = app.config.update(payload)
                app.apply_hotkeys()
                app.sync_library()
                capture_changed = any(updated.get(k) != before.get(k) for k in BUFFER_RESTART_KEYS)
                restarted = (
                    bool(getattr(app.recorder, "restart_buffer_if_running", lambda: False)())
                    if capture_changed
                    else False
                )
                self._send_json({
                    "ok": True,
                    "settings": updated,
                    "hotkeys": app.get_hotkey_status(),
                    "buffer_restarted": restarted,
                })
                return

            if path == "/api/library/scan":
                summary = app.sync_library()
                self._send_json({"ok": True, **summary})
                return

            if path == "/api/library/import":
                src_raw = str(body.get("path") or "").strip().strip('"')
                if not src_raw or "\x00" in src_raw or src_raw.startswith("\\") or src_raw.startswith("//"):
                    self._send_json({"ok": False, "error": "Provide a valid local path to an MP4/MKV/WEBM/MOV video file."}, 400)
                    return
                src = Path(src_raw)
                try:
                    is_valid_file = src.is_file()
                except OSError:
                    is_valid_file = False
                if not is_valid_file or src.suffix.lower() not in SUPPORTED_VIDEO_EXTS:
                    self._send_json({"ok": False, "error": "Provide a valid path to an MP4/MKV/WEBM/MOV video file."}, 400)
                    return
                raw_game = body.get("game")
                if raw_game is not None and not isinstance(raw_game, str):
                    self._send_json({"ok": False, "error": "game must be a string."}, 400)
                    return
                game_val = raw_game.strip() if isinstance(raw_game, str) and raw_game.strip() else None
                clips_dir = Path(app.config.get("clips_dir"))
                clips_dir.mkdir(parents=True, exist_ok=True)
                dst = clips_dir / src.name
                if dst.exists() and dst.resolve() != src.resolve():
                    stamp = datetime.now().strftime("%H%M%S")
                    dst = app.allocate_unique_path(clips_dir / f"{src.stem}_{stamp}{src.suffix}")
                if dst.resolve() != src.resolve():
                    shutil.copy2(src, dst)
                probe_info = app.media.probe(dst)
                clip = app.library.upsert_clip(dst, probe_info=probe_info, game=game_val, category="clip")
                app.media.ensure_thumbnail(clip["id"], dst, clip.get("duration", 0.0))
                self._send_json({"ok": True, "clip": clip})
                return

            if path in ("/api/recorder/buffer/start", "/api/replay/start"):
                self._send_json(app.recorder.start_buffer())
                return

            if path in ("/api/recorder/buffer/stop", "/api/replay/stop"):
                self._send_json(app.recorder.stop_buffer())
                return

            if path in ("/api/recorder/save-replay", "/api/replay/save"):
                self._send_json(app.recorder.save_replay())
                return

            if path in ("/api/recorder/manual/start", "/api/recording/start"):
                self._send_json(app.recorder.start_manual_recording())
                return

            if path in ("/api/recorder/manual/stop", "/api/recording/stop"):
                self._send_json(app.recorder.stop_manual_recording())
                return

            if path in ("/api/recorder/manual/toggle", "/api/recording/toggle"):
                self._send_json(app.recorder.toggle_manual_recording())
                return

            if path == "/api/clips/merge":
                clip_ids = body.get("clip_ids", [])
                if not isinstance(clip_ids, list):
                    self._send_json({"ok": False, "error": "clip_ids must be a list."}, 400)
                    return
                title = str(body.get("title") or "").strip()
                paths: list[Path] = []
                game = "Highlights"
                for cid in clip_ids:
                    c = app.library.get_clip(str(cid))
                    if c and Path(c["file_path"]).is_file():
                        paths.append(Path(c["file_path"]))
                        if game == "Highlights" and c.get("game"):
                            game = c["game"]
                if len(paths) < 2:
                    self._send_json({"ok": False, "error": "Select at least 2 valid clips to merge."}, 400)
                    return
                stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
                clips_dir = Path(app.config.get("clips_dir"))
                clips_dir.mkdir(parents=True, exist_ok=True)
                out_path = app.allocate_unique_path(clips_dir / f"Highlight_{stamp}_merged.mp4")
                result = app.media.merge_clips(paths, out_path)
                if not result.get("ok"):
                    self._send_json(result, 500)
                    return
                probe_info = app.media.probe(out_path)
                new_clip = app.library.upsert_clip(
                    out_path,
                    probe_info=probe_info,
                    title=title or f"{game} Highlight Reel",
                    game=game,
                    category="edited",
                )
                app.media.ensure_thumbnail(new_clip["id"], out_path, new_clip.get("duration", 0.0))
                self._send_json({"ok": True, "clip": new_clip})
                return

            m_trim = re.match(r"^/api/clips/([a-f0-9]+)/trim$", path)
            if m_trim:
                clip_id = m_trim.group(1)
                clip = app.library.get_clip(clip_id)
                if not clip:
                    self._send_json({"ok": False, "error": "Clip not found"}, 404)
                    return
                try:
                    start_val = float(body.get("start", 0.0))
                    end_val = float(body.get("end", clip.get("duration", 1.0)))
                    volume_val = float(body.get("volume", 1.0))
                    fade_in_val = float(body.get("fade_in", 0.0))
                    fade_out_val = float(body.get("fade_out", 0.0))
                except (TypeError, ValueError):
                    self._send_json({"ok": False, "error": "Invalid numeric parameter."}, 400)
                    return
                if not all(math.isfinite(x) for x in (start_val, end_val, volume_val, fade_in_val, fade_out_val)):
                    self._send_json({"ok": False, "error": "Trim parameters must be finite numbers."}, 400)
                    return
                if start_val < 0 or end_val <= start_val:
                    self._send_json({"ok": False, "error": "End time must be greater than start time."}, 400)
                    return
                clip_dur = float(clip.get("duration") or 0.0)
                if clip_dur > 0 and start_val >= clip_dur:
                    self._send_json({"ok": False, "error": "Start time must be less than clip duration."}, 400)
                    return

                src_path = Path(clip["file_path"])
                preset = str(body.get("preset") or "fast").strip().lower()
                if preset not in ALLOWED_EXPORT_PRESETS:
                    self._send_json({"ok": False, "error": f"Unsupported export preset: {preset}"}, 400)
                    return
                overwrite = _parse_bool(body.get("overwrite", False), False) and preset != "gif"
                if overwrite and src_path.suffix.lower() != ".mp4":
                    self._send_json({"ok": False, "error": "Overwrite trim is only supported for MP4 clips."}, 400)
                    return
                ext = ".gif" if preset == "gif" else ".mp4"
                custom_title = str(body.get("title") or "").strip()

                clip_lock = app.get_clip_lock(clip_id)
                if overwrite and not clip_lock.acquire(blocking=False):
                    self._send_json({"ok": False, "error": "Clip is currently being trimmed."}, 409)
                    return
                try:
                    if overwrite:
                        out_path = src_path
                    else:
                        stamp = datetime.now().strftime("%H%M%S")
                        suffix_tag = preset if preset != "fast" else "trim"
                        out_path = app.allocate_unique_path(src_path.with_name(f"{src_path.stem}_{suffix_tag}_{stamp}{ext}"))

                    res = app.media.trim_and_export(
                        source_path=src_path,
                        output_path=out_path,
                        start=start_val,
                        end=end_val,
                        preset=preset,
                        mute=_parse_bool(body.get("mute", False), False),
                        volume=volume_val,
                        fade_in=fade_in_val,
                        fade_out=fade_out_val,
                        encoder=str(app.config.get("encoder", "auto")),
                    )
                    if not res.get("ok"):
                        self._send_json(res, 500)
                        return

                    if preset == "gif":
                        self._send_json({"ok": True, "output_path": str(out_path), "size_bytes": res["size_bytes"], "is_gif": True})
                        return

                    probe_info = app.media.probe(out_path)
                    new_clip = app.library.upsert_clip(
                        out_path,
                        probe_info=probe_info,
                        title=custom_title or (clip["title"] if overwrite else f"{clip['title']} (Trimmed)"),
                        game=clip["game"],
                        category="edited",
                        overwrite_meta=overwrite,
                    )
                    if overwrite:
                        from .library import _cleanup_clip_cache
                        _cleanup_clip_cache(new_clip["id"])
                    app.media.ensure_thumbnail(new_clip["id"], out_path, new_clip.get("duration", 0.0))
                    self._send_json({"ok": True, "clip": new_clip})
                    return
                finally:
                    if overwrite:
                        clip_lock.release()

            m_reveal = re.match(r"^/api/clips/([a-f0-9]+)/reveal$", path)
            if m_reveal:
                clip = app.library.get_clip(m_reveal.group(1))
                if not clip:
                    self._send_json({"ok": False, "error": "Clip not found"}, 404)
                    return
                clip_path = Path(clip["file_path"])
                if not clip_path.is_file():
                    self._send_json({"ok": False, "error": "Clip file not found on disk."}, 404)
                    return
                if platform.system() == "Windows":
                    subprocess.Popen(["explorer", "/select,", str(clip_path)])
                self._send_json({"ok": True, "path": str(clip_path)})
                return

            m_copy = re.match(r"^/api/clips/([a-f0-9]+)/copy-file$", path)
            if m_copy:
                clip = app.library.get_clip(m_copy.group(1))
                if not clip:
                    self._send_json({"ok": False, "error": "Clip not found"}, 404)
                    return
                clip_path = Path(clip["file_path"])
                if not clip_path.is_file():
                    self._send_json({"ok": False, "error": "Clip file not found on disk."}, 404)
                    return
                if platform.system() == "Windows":
                    env = dict(os.environ)
                    env["CLIPDECK_COPY_PATH"] = str(clip_path)
                    try:
                        res = subprocess.run(
                            [
                                "powershell", "-NoProfile", "-WindowStyle", "Hidden",
                                "-Command", "Set-Clipboard -LiteralPath $env:CLIPDECK_COPY_PATH",
                            ],
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=8,
                            env=env,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                        )
                    except (subprocess.TimeoutExpired, OSError) as exc:
                        self._send_json({"ok": False, "error": f"Failed to copy file to clipboard: {exc}"}, 500)
                        return
                    if res.returncode != 0:
                        err = (res.stderr or "Failed to copy file to clipboard.").strip()[:240]
                        self._send_json({"ok": False, "error": err}, 500)
                        return
                self._send_json({"ok": True, "path": str(clip_path)})
                return

            if path == "/api/open-folder":
                clips_dir = Path(app.config.get("clips_dir"))
                clips_dir.mkdir(parents=True, exist_ok=True)
                if platform.system() == "Windows":
                    os.startfile(str(clips_dir))
                self._send_json({"ok": True, "path": str(clips_dir)})
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Not found")

        def do_PATCH(self) -> None:
            if not self._check_security_boundary(mutating=True):
                return
            parsed = urllib.parse.urlparse(self.path)
            m_clip = re.match(r"^/api/clips/([a-f0-9]+)$", parsed.path)
            if not m_clip:
                self.send_error(HTTPStatus.NOT_FOUND, "Not found")
                return
            body = self._read_json()
            if body is None:
                return
            updated = app.library.update_clip(m_clip.group(1), body)
            if not updated:
                self._send_json({"ok": False, "error": "Clip not found"}, 404)
                return
            self._send_json({"ok": True, "clip": updated})

        def do_DELETE(self) -> None:
            if not self._check_security_boundary(mutating=True):
                return
            parsed = urllib.parse.urlparse(self.path)
            m_clip = re.match(r"^/api/clips/([a-f0-9]+)$", parsed.path)
            if not m_clip:
                self.send_error(HTTPStatus.NOT_FOUND, "Not found")
                return
            clip_id = m_clip.group(1)
            clip_lock = app.get_clip_lock(clip_id)
            if not clip_lock.acquire(blocking=False):
                self._send_json({"ok": False, "error": "Clip is currently being trimmed."}, 409)
                return
            try:
                ok, reason = app.library.delete_clip_detailed(clip_id, delete_file=True)
            finally:
                clip_lock.release()
            if ok:
                self._send_json({"ok": True}, 200)
                return
            if reason == "Clip not found.":
                self._send_json({"ok": False, "error": "Clip not found."}, 404)
                return
            self._send_json({"ok": False, "error": reason}, 409)

    return ClipDeckHandler


def start_server(app: ClipDeckApp, host: str = "127.0.0.1", port: int | None = None) -> tuple[ClipDeckHTTPServer, int]:
    """Start the local HTTP server on the configured port (falling back to any open port)."""
    desired_port = port if port is not None else int(app.config.get("port", 18420))
    handler_cls = make_handler(app)
    try:
        server = ClipDeckHTTPServer((host, desired_port), handler_cls)
    except OSError:
        server = ClipDeckHTTPServer((host, 0), handler_cls)
    actual_port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, name="ClipDeckHTTP", daemon=True)
    thread.start()
    return server, actual_port
