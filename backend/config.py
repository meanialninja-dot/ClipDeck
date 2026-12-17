"""Configuration management and hardware encoder detection for ClipDeck."""

from __future__ import annotations

import json
import math
import os
import platform
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

APP_NAME = "ClipDeck"
APP_VERSION = "2.2.0"

ALLOWED_SOUND_CUE_STYLES = ("soft_chime", "subtle_pop", "double_ding", "retro_blip", "off")
ALLOWED_RESOLUTIONS = ("native", "1920x1080", "1280x720")
ALLOWED_ENCODERS = ("auto", "h264_amf", "h264_nvenc", "h264_qsv", "libx264")
ALLOWED_CAPTURE_BACKENDS = ("auto", "vsrc_amf", "ddagrab", "gfxcapture", "gdigrab")
ALLOWED_ENCODER_PRESETS = ("speed", "balanced", "quality")
ALLOWED_EXPORT_PRESETS = ("discord_10mb", "discord_25mb", "web_1080p", "web_720p", "accurate", "fast", "gif")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

DEFAULT_CONFIG: dict[str, Any] = {
    "clips_dir": "",
    "replay_seconds": 60,
    "segment_seconds": 5,
    "fps": 60,
    "resolution": "native",  # "native", "1920x1080", "1280x720"
    "video_bitrate_kbps": 16000,
    "audio_bitrate_kbps": 192,
    "encoder": "auto",  # "auto", "h264_amf", "h264_nvenc", "h264_qsv", "libx264"
    "encoder_preset": "speed",  # "speed", "balanced", "quality"
    "capture_backend": "auto",  # "auto", "ddagrab", "gdigrab"
    "zero_copy_gpu": True,
    "low_priority_capture": False,
    "config_schema_version": 3,
    "draw_mouse": True,
    "display_index": 0,
    # 3-channel audio routing (WASAPI loopback for Game & Discord Chat + Capture for Mic)
    "capture_audio": True,
    "game_audio_device": "",
    "chat_audio_device": "",
    "mic_audio_device": "",
    "game_audio_device_name": "",
    "chat_audio_device_name": "",
    "mic_audio_device_name": "",
    "game_audio_volume": 0.75,
    "chat_audio_volume": 1.0,
    "mic_audio_volume": 1.8,
    "mic_voice_boost": True,
    "duck_game_on_mic": False,
    "show_all_audio_devices": False,
    "hotkey_save_replay": "Alt+F10",
    "hotkey_toggle_record": "Alt+F9",
    "play_sound_cue": True,
    "sound_cue_style": "soft_chime",  # "soft_chime", "subtle_pop", "double_ding", "retro_blip", "off"
    "sound_cue_volume": 0.25,  # 0.0 to 1.0 (default gentle 25%)
    "auto_start_buffer": False,
    "filename_template": "{game}_{date}_{time}",
    "auto_subfolder_by_game": False,
    "max_storage_gb": 0,  # 0 = unlimited, up to 10000
    "default_export_preset": "discord_10mb",
    "default_loop_trim": True,
    "editor_autoplay": False,
    "accent_color": "#f97316",
    "port": 18420,
}


def get_app_data_dir() -> Path:
    """Return persistent application data directory."""
    if platform.system() == "Windows":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    app_dir = base / APP_NAME
    app_dir.mkdir(parents=True, exist_ok=True)
    return app_dir


def get_default_clips_dir() -> Path:
    """Return default directory for saved clips."""
    videos = Path.home() / "Videos" / APP_NAME
    videos.mkdir(parents=True, exist_ok=True)
    return videos


def get_cache_dir() -> Path:
    """Return cache directory for thumbnails and filmstrips."""
    cache = get_app_data_dir() / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    return cache


def get_buffer_dir() -> Path:
    """Return temporary directory for ring buffer segments."""
    buf = get_app_data_dir() / "buffer"
    buf.mkdir(parents=True, exist_ok=True)
    return buf


def find_binary(name: str) -> str | None:
    """Locate ffmpeg or ffprobe on PATH or common Windows install paths."""
    found = shutil.which(name)
    if found:
        return found

    if platform.system() == "Windows":
        candidates = [
            Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / f"{name}.exe",
            Path("C:/ffmpeg/bin") / f"{name}.exe",
            Path("C:/Program Files/ffmpeg/bin") / f"{name}.exe",
            Path.home() / "scoop" / "shims" / f"{name}.exe",
        ]
        winget_pkgs = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
        if winget_pkgs.exists():
            for match in winget_pkgs.glob(f"*FFmpeg*/**/bin/{name}.exe"):
                candidates.insert(0, match)
        for path in candidates:
            if path.is_file():
                return str(path)
    return None


def probe_ffmpeg_capabilities(ffmpeg_path: str | None) -> dict[str, Any]:
    """Inspect installed FFmpeg for available hardware encoders and capture filters."""
    info: dict[str, Any] = {
        "ffmpeg_path": ffmpeg_path,
        "available": bool(ffmpeg_path),
        "encoders": ["libx264"],
        "recommended_encoder": "libx264",
        "supports_ddagrab": False,
        "supports_gfxcapture": False,
        "supports_vsrc_amf": False,
        "supports_vpp_amf": False,
        "supports_scale_d3d11": False,
        "supports_d3d11va": False,
        "version": "",
    }
    if not ffmpeg_path:
        return info

    creationflags = subprocess.CREATE_NO_WINDOW if platform.system() == "Windows" else 0

    try:
        ver_out = subprocess.run(
            [ffmpeg_path, "-version"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=creationflags,
        )
        if ver_out.stdout:
            info["version"] = ver_out.stdout.splitlines()[0].strip()
    except Exception:
        pass

    try:
        enc_out = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=creationflags,
        )
        text = enc_out.stdout or ""
        detected = []
        for enc in ("h264_amf", "h264_nvenc", "h264_qsv", "libx264"):
            if f" {enc} " in text or f"\t{enc} " in text:
                detected.append(enc)
        if detected:
            info["encoders"] = detected
            info["recommended_encoder"] = _pick_working_encoder(ffmpeg_path, detected, creationflags)
    except Exception:
        pass

    try:
        flt_out = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=creationflags,
        )
        flt_txt = flt_out.stdout or ""
        if " ddagrab " in flt_txt:
            info["supports_ddagrab"] = True
        if " gfxcapture " in flt_txt:
            info["supports_gfxcapture"] = True
        if " vsrc_amf " in flt_txt:
            info["supports_vsrc_amf"] = True
        if " vpp_amf " in flt_txt:
            info["supports_vpp_amf"] = True
        if " scale_d3d11 " in flt_txt:
            info["supports_scale_d3d11"] = True
    except Exception:
        pass

    try:
        hw_out = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-hwaccels"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=creationflags,
        )
        if "d3d11va" in (hw_out.stdout or "").lower():
            info["supports_d3d11va"] = True
    except Exception:
        pass

    return info


def _pick_working_encoder(ffmpeg_path: str, candidates: list[str], creationflags: int) -> str:
    """Smoke-test hardware encoders with a 1-frame null encode so we pick one that works on this GPU."""
    for enc in candidates:
        if enc == "libx264":
            return enc
        try:
            res = subprocess.run(
                [
                    ffmpeg_path,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=256x256:d=0.05",
                    "-frames:v",
                    "1",
                    "-c:v",
                    enc,
                    "-f",
                    "null",
                    "-",
                ],
                capture_output=True,
                text=True,
                timeout=6,
                creationflags=creationflags,
            )
            if res.returncode == 0:
                return enc
        except Exception:
            continue
    return "libx264"


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


class ConfigManager:
    """Thread-safe JSON configuration loader and saver with atomic writes."""

    def __init__(self, config_path: Path | None = None) -> None:
        self.config_path = config_path or (get_app_data_dir() / "config.json")
        self._lock = threading.RLock()
        self.data: dict[str, Any] = dict(DEFAULT_CONFIG)
        self.load()

    def _ensure_clips_dir(self, target: str) -> str:
        raw = str(target or "").strip()
        if not raw or "\x00" in raw:
            fallback = get_default_clips_dir()
            fallback.mkdir(parents=True, exist_ok=True)
            return str(fallback)
        try:
            p = Path(raw)
            p.mkdir(parents=True, exist_ok=True)
            return str(p)
        except (OSError, ValueError):
            fallback = get_default_clips_dir()
            fallback.mkdir(parents=True, exist_ok=True)
            return str(fallback)

    def load(self) -> dict[str, Any]:
        with self._lock:
            self.data = dict(DEFAULT_CONFIG)
            load_failed = False
            if self.config_path.exists():
                try:
                    loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        if "desktop_audio_device" in loaded and not loaded.get("game_audio_device"):
                            loaded["game_audio_device"] = loaded["desktop_audio_device"]
                        try:
                            schema_ver = int(loaded.get("config_schema_version", 1) or 1)
                        except (TypeError, ValueError, OverflowError):
                            schema_ver = 1
                        if schema_ver < 2:
                            loaded["low_priority_capture"] = False
                        if schema_ver < 3:
                            if loaded.get("default_export_preset") in (None, "", "fast"):
                                loaded["default_export_preset"] = "discord_10mb"
                            loaded["config_schema_version"] = 3
                        self.data = self._sanitize_updates(self.data, loaded)
                    else:
                        load_failed = True
                except Exception:
                    load_failed = True
            clips_dir = str(self.data.get("clips_dir") or get_default_clips_dir())
            self.data["clips_dir"] = self._ensure_clips_dir(clips_dir)
            # Never overwrite an existing config.json if reading/parsing failed (prevents wiping audio IDs on boot)
            if not load_failed:
                self.save()
            return dict(self.data)

    def save(self) -> None:
        with self._lock:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(self.data, indent=2)
            tmp = self.config_path.with_name(
                f".{self.config_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            try:
                tmp.write_text(payload, encoding="utf-8")
                os.replace(tmp, self.config_path)
            finally:
                tmp.unlink(missing_ok=True)

    def reset_defaults(self) -> dict[str, Any]:
        """Restore DEFAULT_CONFIG (using default clips_dir) and save atomically."""
        with self._lock:
            fresh = dict(DEFAULT_CONFIG)
            fresh["clips_dir"] = self._ensure_clips_dir(str(get_default_clips_dir()))
            self.data = fresh
            self.save()
            return dict(self.data)

    def _sanitize_updates(self, base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
        candidate = dict(base)
        for key, value in patch.items():
            if key not in DEFAULT_CONFIG or value is None:
                continue
            if key in ("replay_seconds", "segment_seconds", "fps", "video_bitrate_kbps", "audio_bitrate_kbps", "display_index", "port"):
                if isinstance(value, bool):
                    continue
                try:
                    val = int(value)
                except (TypeError, ValueError, OverflowError):
                    continue
                bounds = {
                    "replay_seconds": (15, 600),
                    "segment_seconds": (2, 15),
                    "fps": (15, 144),
                    "video_bitrate_kbps": (1000, 80000),
                    "audio_bitrate_kbps": (64, 320),
                    "display_index": (0, 8),
                    "port": (1024, 65535),
                }
                lo, hi = bounds[key]
                candidate[key] = max(lo, min(hi, val))
            elif key in ("game_audio_volume", "chat_audio_volume"):
                if isinstance(value, bool):
                    continue
                try:
                    fv = float(value)
                    if not math.isfinite(fv):
                        continue
                    candidate[key] = max(0.0, min(2.0, fv))
                except (TypeError, ValueError, OverflowError):
                    continue
            elif key == "mic_audio_volume":
                if isinstance(value, bool):
                    continue
                try:
                    fv = float(value)
                    if not math.isfinite(fv):
                        continue
                    candidate[key] = max(0.0, min(4.0, fv))
                except (TypeError, ValueError, OverflowError):
                    continue
            elif key == "sound_cue_style":
                if isinstance(value, str):
                    s = value.strip().lower()
                    if s in ALLOWED_SOUND_CUE_STYLES:
                        candidate[key] = s
            elif key == "sound_cue_volume":
                if isinstance(value, bool):
                    continue
                try:
                    fv = float(value)
                    if not math.isfinite(fv):
                        continue
                    candidate[key] = round(max(0.0, min(1.0, fv)), 3)
                except (TypeError, ValueError, OverflowError):
                    continue
            elif key == "encoder_preset":
                if isinstance(value, str):
                    s = value.strip().lower()
                    if s in ALLOWED_ENCODER_PRESETS:
                        candidate[key] = s
            elif key == "default_export_preset":
                if isinstance(value, str):
                    s = value.strip().lower()
                    if s in ALLOWED_EXPORT_PRESETS:
                        candidate[key] = s
            elif key == "resolution":
                if isinstance(value, str):
                    s = value.strip().lower()
                    if s in ALLOWED_RESOLUTIONS:
                        candidate[key] = s
            elif key == "encoder":
                if isinstance(value, str):
                    s = value.strip().lower()
                    if s in ALLOWED_ENCODERS:
                        candidate[key] = s
            elif key == "capture_backend":
                if isinstance(value, str):
                    s = value.strip().lower()
                    if s in ALLOWED_CAPTURE_BACKENDS:
                        candidate[key] = s
            elif key == "filename_template":
                if isinstance(value, str):
                    s = value.strip()
                    if s and len(s) <= 80 and "\x00" not in s:
                        candidate[key] = s
            elif key == "max_storage_gb":
                if isinstance(value, bool):
                    continue
                try:
                    fv = float(value)
                    if not math.isfinite(fv):
                        continue
                    gb = max(0.0, min(10000.0, fv))
                    candidate[key] = int(gb) if gb.is_integer() else round(gb, 2)
                except (TypeError, ValueError, OverflowError):
                    continue
            elif key == "accent_color":
                if isinstance(value, str):
                    s = value.strip()
                    if _HEX_COLOR_RE.fullmatch(s):
                        candidate[key] = s.lower()
            elif key in (
                "mic_voice_boost",
                "duck_game_on_mic",
                "draw_mouse",
                "auto_subfolder_by_game",
                "default_loop_trim",
                "editor_autoplay",
                "zero_copy_gpu",
                "low_priority_capture",
                "capture_audio",
                "show_all_audio_devices",
                "play_sound_cue",
                "auto_start_buffer",
            ):
                candidate[key] = _coerce_bool(value)
            elif key == "clips_dir":
                if isinstance(value, str):
                    s = value.strip()
                    if s and "\x00" not in s:
                        candidate[key] = s
            elif key in (
                "hotkey_save_replay",
                "hotkey_toggle_record",
                "game_audio_device",
                "chat_audio_device",
                "mic_audio_device", "game_audio_device_name", "chat_audio_device_name", "mic_audio_device_name",
            ):
                if isinstance(value, str) and "\x00" not in value and len(value) <= 260:
                    candidate[key] = value.strip()
        for id_key, name_key in (
            ("game_audio_device", "game_audio_device_name"),
            ("chat_audio_device", "chat_audio_device_name"),
            ("mic_audio_device", "mic_audio_device_name"),
        ):
            if id_key in patch and name_key not in patch:
                new_id = str(candidate.get(id_key) or "").strip()
                old_id = str(base.get(id_key) or "").strip()
                if not new_id:
                    candidate[name_key] = ""
                elif new_id != old_id:
                    candidate[name_key] = new_id[len("dshow:"):] if new_id.startswith("dshow:") else ""
        return candidate

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            candidate = self._sanitize_updates(self.data, patch)
            clips_dir = str(candidate.get("clips_dir") or get_default_clips_dir())
            candidate["clips_dir"] = self._ensure_clips_dir(clips_dir)
            json.dumps(candidate)
            self.data = candidate
            self.save()
            return dict(self.data)

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self.data.get(key, default)
