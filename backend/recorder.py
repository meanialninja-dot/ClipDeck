"""Instant Replay ring buffer and manual desktop recorder powered by FFmpeg + WASAPI.

Supports 3 independent audio channels:
1. Game Audio (WASAPI Loopback, e.g., VoiceMeeter Input / VAIO)
2. Discord / Chat Audio (WASAPI Loopback, e.g., VoiceMeeter VAIO3 Input)
3. Microphone (WASAPI Capture, e.g., USB Microphone)

Optimized for low background CPU/GPU overhead on Windows 11:
- 3-tier automatic capture ladder:
    1. ddagrab Zero-Copy D3D11 -> Hardware Encoder (lowest overhead)
    2. ddagrab hwdownload -> Hardware Encoder
    3. gdigrab -> Hardware Encoder (universal fallback)
- BELOW_NORMAL_PRIORITY_CLASS + output -threads 2 so games always win CPU scheduling
- Forced periodic keyframes + exact tail-trimming so Save Replay strictly clips replay_seconds
"""

from __future__ import annotations

from collections import deque
import math
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import ConfigManager, get_app_data_dir, get_buffer_dir
from .hotkeys import get_active_window_title, play_cue_sound
from .library import ClipLibrary
from .media import MediaProcessor
from .wasapi import (
    WasapiPipeStream,
    classify_wasapi_for_channels,
    list_wasapi_devices,
)

IS_WINDOWS = platform.system() == "Windows"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000

_ENCODER_PRESET_MAP: dict[str, dict[str, str]] = {
    "h264_amf": {"speed": "speed", "balanced": "balanced", "quality": "quality"},
    "h264_nvenc": {"speed": "p1", "balanced": "p4", "quality": "p6"},
    "h264_qsv": {"speed": "veryfast", "balanced": "medium", "quality": "slow"},
    "libx264": {"speed": "ultrafast", "balanced": "veryfast", "quality": "fast"},
}


def _select_h264_level(width: int, height: int, fps: float) -> str:
    pixels = max(1, int(width)) * max(1, int(height))
    rate = max(1.0, float(fps))
    if rate > 60.0 and pixels > 1920 * 1080:
        return "5.2"
    if rate > 60.0:
        return "5.2"
    if pixels <= 1920 * 1080:
        return "4.2"
    return "5.1"



def list_dshow_audio_names(ffmpeg_path: str | None) -> list[str]:
    """Fallback enumeration of DirectShow audio capture devices via FFmpeg."""
    if not IS_WINDOWS or not ffmpeg_path:
        return []
    try:
        res = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=CREATE_NO_WINDOW,
        )
        output = (res.stderr or "") + "\n" + (res.stdout or "")
        devices: list[str] = []
        in_audio = False
        for line in output.splitlines():
            if "DirectShow audio devices" in line:
                in_audio = True
                continue
            if "DirectShow video devices" in line:
                in_audio = False
                continue
            if "(audio)" in line or in_audio:
                if "Alternative name" in line:
                    continue
                m = re.search(r'"([^"]+)"', line)
                if m:
                    name = m.group(1).strip()
                    if name and name not in devices:
                        devices.append(name)
        return devices
    except Exception:
        return []


def get_audio_channel_devices(ffmpeg_path: str | None) -> dict[str, list[dict[str, Any]]]:
    """Return structured device lists for Game, Discord Chat, and Microphone channels."""
    wasapi = list_wasapi_devices()
    dshow_fallback = list_dshow_audio_names(ffmpeg_path) if (not wasapi["render"] and not wasapi["capture"]) else None
    return classify_wasapi_for_channels(wasapi, dshow_fallback=dshow_fallback)


_WIN_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _sanitize_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(name or "").strip()).strip("._")
    if not cleaned or cleaned in (".", ".."):
        return "Desktop"
    base_upper = cleaned.split(".", 1)[0].upper()
    if base_upper in _WIN_RESERVED_NAMES:
        cleaned = f"{cleaned}_clip"
    return cleaned[:42].rstrip("._") or "Desktop"


def _render_filename_stem(template: str, game_name: str, now: datetime, is_recording: bool = False) -> str:
    """Render a user filename template safely with {game}, {date}, {time}, {datetime}, {type}."""
    tpl = (template or "").strip() or "{game}_{date}_{time}"
    safe_game = _sanitize_name(game_name)
    date_str = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%H-%M-%S")
    tokens = {
        "game": safe_game,
        "date": date_str,
        "time": time_str,
        "datetime": f"{date_str}_{time_str}",
        "type": "REC" if is_recording else "CLIP",
    }

    def _repl(match: re.Match[str]) -> str:
        return tokens.get(match.group(1).strip().lower(), "")

    rendered = re.sub(r"\{([^{}]+)\}", _repl, tpl)
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", rendered.strip()).strip("._-")
    if not cleaned:
        cleaned = f"{safe_game}_{date_str}_{time_str}"
    else:
        cleaned = cleaned[:96]
    if is_recording and not re.search(r"\{\s*type\s*\}", tpl, re.IGNORECASE) and not cleaned.upper().startswith("REC_"):
        cleaned = f"REC_{cleaned}"
    return cleaned


def _pcm_ch_layout(channels: int) -> str:
    """Return a modern FFmpeg 5.1/6/7/8/9 -ch_layout value for a raw PCM channel count."""
    mapping = {
        1: "mono",
        2: "stereo",
        4: "quad",
        6: "5.1",
        8: "7.1",
    }
    ch = max(1, min(16, int(channels or 2)))
    return mapping.get(ch, f"{ch}c")


def _extract_meaningful_ffmpeg_error(stderr_text: str, fallback: str) -> str:
    lines = [ln.strip() for ln in stderr_text.splitlines() if ln.strip()]
    if not lines:
        return fallback
    # Prefer the specific root-cause line over generic trailing FFmpeg wrapper lines
    generic = (
        "error opening input",
        "error opening output",
        "error parsing options",
        "conversion failed",
        "nothing was written into output file",
    )
    for ln in reversed(lines):
        low = ln.lower()
        if not any(g in low for g in generic):
            return ln[:240]
    return lines[-1][:240]


def _write_ffmpeg_debug_log(cmd: list[str], stderr_text: str) -> None:
    try:
        log_path = get_app_data_dir() / "last_ffmpeg.log"
        log_path.write_text(
            f"Timestamp: {datetime.now().isoformat()}\n"
            f"Command: {' '.join(cmd)}\n\n"
            f"Stderr:\n{stderr_text}\n",
            encoding="utf-8",
        )
    except Exception:
        pass


class ClipRecorder:
    """Manages the Instant Replay ring buffer and manual full-length recordings."""

    def __init__(
        self,
        config: ConfigManager,
        library: ClipLibrary,
        media: MediaProcessor,
        capabilities: dict[str, Any],
    ) -> None:
        self.config = config
        self.library = library
        self.media = media
        self.capabilities = capabilities

        self._lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._restart_lock = threading.Lock()
        self._starting_buffer: bool = False
        self._restart_pending: bool = False
        self._starting_manual: bool = False
        self._buffer_gen: int = 0
        self._manual_gen: int = 0
        self._buffer_proc: subprocess.Popen | None = None
        self._buffer_stderr: deque[str] = deque(maxlen=200)
        self._buffer_started_at: float | None = None
        self._buffer_dir: Path = get_buffer_dir()
        self._buffer_audio_streams: list[WasapiPipeStream] = []
        self._active_zero_copy: bool = False
        self._manual_zero_copy: bool = False
        self._active_backend_used: str = "auto"
        self._active_encoder_used: str = "auto"
        self._active_replay_seconds: int = int(self.config.get("replay_seconds", 60))
        self._active_segment_seconds: int = int(self.config.get("segment_seconds", 5))

        self._manual_proc: subprocess.Popen | None = None
        self._manual_stderr: deque[str] = deque(maxlen=200)
        self._manual_started_at: float | None = None
        self._manual_output: Path | None = None
        self._manual_tmp_output: Path | None = None
        self._manual_game: str = "Desktop"
        self._manual_audio_streams: list[WasapiPipeStream] = []

        self._last_error: str = ""
        self._last_saved_clip: dict[str, Any] | None = None
        self._blacklisted_backends: set[str] = set()
        self._watchdog_recovery_count: int = 0
        self._last_working_key: tuple[str, str, str, bool] | None = None
        self._last_working_attempt: tuple[str | None, bool, str | None] | None = None
        self._watchdog_stop: threading.Event = threading.Event()
        self._watchdog_thread: threading.Thread | None = None

    def _fail(self, msg: str) -> dict[str, Any]:
        with self._lock:
            self._last_error = msg
        return {"ok": False, "error": msg}

    def _play_cue(self, kind: str) -> None:
        if not self.config.get("play_sound_cue", True):
            return
        style = str(self.config.get("sound_cue_style", "soft_chime"))
        try:
            volume = float(self.config.get("sound_cue_volume", 0.25))
        except (TypeError, ValueError):
            volume = 0.25
        play_cue_sound(kind, style=style, volume=volume)

    def _build_output_path(self, game_name: str, is_recording: bool = False) -> Path:
        """Build a collision-safe output path honoring filename_template and auto_subfolder_by_game."""
        now = datetime.now()
        template = str(self.config.get("filename_template", "{game}_{date}_{time}"))
        stem = _render_filename_stem(template, game_name, now, is_recording=is_recording)

        clips_dir = Path(self.config.get("clips_dir"))
        if self.config.get("auto_subfolder_by_game", False):
            target_dir = clips_dir / _sanitize_name(game_name)
        else:
            target_dir = clips_dir
        target_dir.mkdir(parents=True, exist_ok=True)

        out_path = target_dir / f"{stem}.mp4"
        if out_path.exists():
            idx = 1
            while True:
                cand = target_dir / f"{stem}_{idx}.mp4"
                if not cand.exists():
                    out_path = cand
                    break
                idx += 1
        return out_path

    def _enforce_storage_cap(self, exclude_clip_id: str | None = None) -> int:
        """If max_storage_gb > 0, prune oldest non-favorite clips until library size is under cap."""
        try:
            max_gb = float(self.config.get("max_storage_gb", 0) or 0)
        except (TypeError, ValueError):
            return 0
        if max_gb <= 0:
            return 0

        cap_bytes = int(max_gb * (1024 ** 3))
        stats = self.library.get_stats()
        total_bytes = int(stats.get("total_bytes") or 0)
        if total_bytes <= cap_bytes:
            return 0

        pruned = 0
        for clip in self.library.list_clips(sort_by="oldest"):
            if total_bytes <= cap_bytes:
                break
            if clip.get("favorite"):
                continue
            if exclude_clip_id and clip.get("id") == exclude_clip_id:
                continue
            clip_size = int(clip.get("size_bytes") or 0)
            ok, _ = self.library.delete_clip_detailed(clip["id"], delete_file=True)
            if ok:
                total_bytes = max(0, total_bytes - clip_size)
                pruned += 1
        return pruned

    def _spawn_flags(self) -> int:
        if not IS_WINDOWS:
            return 0
        flags = CREATE_NO_WINDOW
        if self.config.get("low_priority_capture", False):
            flags |= BELOW_NORMAL_PRIORITY_CLASS
        return flags

    def status(self) -> dict[str, Any]:
        recover_tmp: Path | None = None
        recover_out: Path | None = None
        recover_game: str = "Desktop"

        with self._lock:
            buf_alive = self._buffer_proc is not None and self._buffer_proc.poll() is None
            watchdog_active = (
                self._watchdog_thread is not None
                and self._watchdog_thread.is_alive()
                and not self._watchdog_stop.is_set()
            )
            if not buf_alive and self._buffer_proc is not None and not watchdog_active:
                self._capture_proc_error(self._buffer_proc, "Replay buffer stopped unexpectedly", self._buffer_stderr)
                self._buffer_proc = None
                self._buffer_started_at = None
                self._active_zero_copy = False
                _stop_audio_streams(self._buffer_audio_streams)
                self._buffer_audio_streams = []

            rec_alive = self._manual_proc is not None and self._manual_proc.poll() is None
            if not rec_alive and self._manual_proc is not None:
                self._capture_proc_error(self._manual_proc, "Manual recording stopped unexpectedly", self._manual_stderr)
                recover_tmp = self._manual_tmp_output
                recover_out = self._manual_output
                recover_game = self._manual_game
                self._manual_proc = None
                self._manual_started_at = None
                self._manual_output = None
                self._manual_tmp_output = None
                self._manual_zero_copy = False
                _stop_audio_streams(self._manual_audio_streams)
                self._manual_audio_streams = []

            buf_uptime = round(time.time() - self._buffer_started_at, 1) if (buf_alive and self._buffer_started_at) else 0.0
            rec_uptime = round(time.time() - self._manual_started_at, 1) if (rec_alive and self._manual_started_at) else 0.0
            active_streams = self._buffer_audio_streams if buf_alive else (self._manual_audio_streams if rec_alive else [])

            result = {
                "buffer_active": buf_alive,
                "buffer_uptime": buf_uptime,
                "replay_seconds": self._active_replay_seconds if buf_alive else int(self.config.get("replay_seconds", 60)),
                "recording_active": rec_alive,
                "recording_uptime": rec_uptime,
                "last_error": self._last_error,
                "last_saved_clip": self._last_saved_clip,
                "active_encoder": self._active_encoder_used if (buf_alive or rec_alive) else self._resolved_encoder(),
                "capture_backend": self._active_backend_used if (buf_alive or rec_alive) else self._resolved_capture_backend(),
                "zero_copy_active": (self._active_zero_copy and buf_alive) or (self._manual_zero_copy and rec_alive),
                "active_audio_channels": sum(1 for s in active_streams if getattr(s, "is_alive", True)),
            }

        # Recover orphaned .tmp_REC_* file if manual recording crashed after writing usable media
        if recover_tmp and recover_out and recover_tmp.is_file():
            try:
                if recover_tmp.stat().st_size > 1024:
                    self.media.remux_faststart(recover_tmp)
                    self.media._safe_replace(recover_tmp, recover_out)
                    probe_info = self.media.probe(recover_out)
                    clip = self.library.upsert_clip(
                        recover_out,
                        probe_info=probe_info,
                        title=f"{recover_game} Recording {datetime.now().strftime('%H:%M')}",
                        game=recover_game,
                        category="recording",
                    )
                    self.media.ensure_thumbnail(clip["id"], recover_out, clip.get("duration", 0.0))
                    with self._lock:
                        self._last_saved_clip = clip
                    result["last_saved_clip"] = clip
                    self._enforce_storage_cap(exclude_clip_id=clip["id"])
                else:
                    recover_tmp.unlink(missing_ok=True)
            except Exception:
                pass

        return result

    def _resolved_encoder(self) -> str:
        enc = str(self.config.get("encoder", "auto"))
        if enc == "auto":
            return str(self.capabilities.get("recommended_encoder", "libx264"))
        return enc

    def _resolved_capture_backend(self) -> str:
        backend = str(self.config.get("capture_backend", "auto"))
        if backend == "auto":
            # Prefer Windows Graphics Capture (gfxcapture) first: it grabs from the DWM compositor
            # and survives DX12 fullscreen flips, Alt-Tab, 144Hz VRR/FreeSync, and UAC without going black.
            if self.capabilities.get("supports_gfxcapture") and "gfxcapture" not in self._blacklisted_backends:
                return "gfxcapture"
            if self.capabilities.get("supports_ddagrab") and "ddagrab" not in self._blacklisted_backends:
                return "ddagrab"
            return "gdigrab"
        return backend

    def _capture_proc_error(self, proc: subprocess.Popen, fallback: str, lines_buf: deque[str] | None = None) -> None:
        if lines_buf:
            err_txt = "\n".join(list(lines_buf)).strip()
            if err_txt:
                _write_ffmpeg_debug_log(["post-startup-exit"], err_txt)
                self._last_error = _extract_meaningful_ffmpeg_error(err_txt, fallback)
                return
        self._last_error = fallback

    def _can_use_zero_copy(self, encoder: str, backend: str, resolution: str) -> bool:
        if not IS_WINDOWS or not bool(self.config.get("zero_copy_gpu", True)):
            return False
        if backend == "vsrc_amf":
            return (
                encoder == "h264_amf"
                and bool(self.capabilities.get("supports_vsrc_amf"))
                and bool(self.capabilities.get("supports_vpp_amf"))
            )
        if backend == "ddagrab":
            if not (self.capabilities.get("supports_ddagrab") and self.capabilities.get("supports_d3d11va")):
                return False
            # AMD D3D11 drivers reject scale_d3d11 BGRA->NV12 with 0x80070057; keep ddagrab zero-copy for NVENC only
            if self.capabilities.get("supports_scale_d3d11") and encoder == "h264_nvenc":
                return True
            return encoder == "h264_nvenc" and resolution == "native"
        if backend == "gfxcapture":
            # gfxcapture emits D3D11 BGRA textures; NVENC accepts them natively, whereas AMD h264_amf requires NV12
            return (
                bool(self.capabilities.get("supports_gfxcapture"))
                and encoder == "h264_nvenc"
            )
        return False

    def _open_audio_channels(self) -> tuple[list[dict[str, Any]], list[WasapiPipeStream], str]:
        """Start WASAPI pipe streams (or dshow specs) with reboot-safe name re-resolution and default fallback."""
        if not IS_WINDOWS or not self.config.get("capture_audio", True):
            return [], [], ""

        wasapi = list_wasapi_devices()
        by_id: dict[str, dict[str, Any]] = {}
        by_name_flow: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for flow_key in ("render", "capture"):
            for item in wasapi.get(flow_key, []):
                iid = str(item.get("id") or "")
                iname = str(item.get("name") or "").strip().lower()
                enriched = {**item, "flow": flow_key}
                if iid:
                    by_id[iid] = enriched
                if iname:
                    by_name_flow.setdefault((flow_key, iname), []).append(enriched)

        channel_specs = [
            ("game", "game_audio_device", "game_audio_device_name", float(self.config.get("game_audio_volume", 0.75)), True),
            ("chat", "chat_audio_device", "chat_audio_device_name", float(self.config.get("chat_audio_volume", 1.0)), True),
            ("mic", "mic_audio_device", "mic_audio_device_name", float(self.config.get("mic_audio_volume", 1.8)), False),
        ]

        inputs: list[dict[str, Any]] = []
        streams: list[WasapiPipeStream] = []
        seen_ids: set[str] = set()
        config_fixes: dict[str, Any] = {}
        warnings: list[str] = []
        any_configured = False

        for label, id_key, name_key, vol, default_loopback in channel_specs:
            dev_id = str(self.config.get(id_key, "")).strip()
            saved_name = str(self.config.get(name_key, "")).strip()
            if not dev_id:
                continue
            any_configured = True

            max_vol = 4.0 if label == "mic" else 2.0
            if dev_id.startswith("dshow:"):
                if dev_id in seen_ids:
                    continue
                seen_ids.add(dev_id)
                dshow_name = dev_id[len("dshow:"):]
                inputs.append({"kind": "dshow", "label": label, "name": dshow_name, "volume": max(0.0, min(max_vol, vol))})
                continue

            pending_fix: dict[str, Any] = {}
            resolved_item = by_id.get(dev_id)
            if resolved_item is None and saved_name:
                if dev_id.startswith("{0.0.0."):
                    expected_flow = "render"
                elif dev_id.startswith("{0.0.1."):
                    expected_flow = "capture"
                else:
                    expected_flow = "render" if default_loopback else "capture"
                candidates = by_name_flow.get((expected_flow, saved_name.lower()), [])
                resolved_item = next((c for c in candidates if str(c.get("id") or "") not in seen_ids), None)
                if resolved_item is None and candidates:
                    resolved_item = candidates[0]
                if resolved_item is not None:
                    dev_id = str(resolved_item["id"])
                    pending_fix[id_key] = dev_id
                    pending_fix[name_key] = str(resolved_item.get("name") or saved_name)
            elif resolved_item is not None and not saved_name:
                pending_fix[name_key] = str(resolved_item.get("name") or "")

            if resolved_item is None:
                warnings.append(f"{label.title()} audio device offline/missing")
                continue

            if not dev_id or dev_id in seen_ids:
                continue

            flow = str(resolved_item.get("flow") or "")
            use_loopback = (flow == "render") if flow else default_loopback

            stream = WasapiPipeStream(device_id=dev_id, loopback=use_loopback, label=label)
            ok, err = stream.start()
            if not ok:
                warnings.append(f"{label.title()} audio skipped: {err}")
                continue
            seen_ids.add(dev_id)
            if pending_fix:
                config_fixes.update(pending_fix)
            streams.append(stream)
            inputs.append({
                "kind": "pipe",
                "label": label,
                "pipe_name": stream.pipe_name,
                "fmt": stream.ffmpeg_fmt,
                "rate": stream.sample_rate,
                "channels": stream.channels,
                "volume": max(0.0, min(max_vol, vol)),
            })

        if config_fixes:
            try:
                self.config.update(config_fixes)
            except Exception:
                pass

        # Safety net: if capture_audio is enabled and ZERO channels opened (e.g., blank config or all IDs stale after reboot),
        # automatically bind the active Windows default render endpoint (or default capture if no render exists).
        if not inputs:
            fallback_list = wasapi.get("render") or []
            fallback_loopback = True
            fallback_label = "game"
            fallback_vol = max(0.0, min(2.0, float(self.config.get("game_audio_volume", 0.75))))
            if not fallback_list and wasapi.get("capture"):
                fallback_list = wasapi["capture"]
                fallback_loopback = False
                fallback_label = "mic"
                fallback_vol = max(0.0, min(4.0, float(self.config.get("mic_audio_volume", 1.8))))
            if fallback_list:
                default_dev = next((d for d in fallback_list if d.get("is_default")), fallback_list[0])
                def_id = str(default_dev.get("id") or "")
                if def_id:
                    stream = WasapiPipeStream(device_id=def_id, loopback=fallback_loopback, label=fallback_label)
                    ok, err = stream.start()
                    if ok:
                        streams.append(stream)
                        inputs.append({
                            "kind": "pipe",
                            "label": fallback_label,
                            "pipe_name": stream.pipe_name,
                            "fmt": stream.ffmpeg_fmt,
                            "rate": stream.sample_rate,
                            "channels": stream.channels,
                            "volume": fallback_vol,
                        })
                    else:
                        warnings.append(f"Default audio fallback failed: {err}")
            elif not any_configured:
                warnings.append("No WASAPI audio endpoints found")

        if warnings:
            with self._lock:
                self._last_error = "; ".join(warnings)[:240]

        return inputs, streams, ""

    def _build_capture_cmd(
        self,
        output_args: list[str],
        audio_inputs: list[dict[str, Any]],
        allow_zero_copy: bool = True,
        force_backend: str | None = None,
        force_encoder: str | None = None,
    ) -> tuple[list[str], bool, str]:
        """Build a valid FFmpeg capture command where video is ALWAYS input 0 (-i)."""
        ffmpeg = self.capabilities.get("ffmpeg_path")
        if not ffmpeg:
            raise RuntimeError("FFmpeg is not installed or not found on PATH.")

        fps = int(self.config.get("fps", 60))
        resolution = str(self.config.get("resolution", "native"))
        bitrate = int(self.config.get("video_bitrate_kbps", 16000))
        audio_bitrate = int(self.config.get("audio_bitrate_kbps", 192))
        display_idx = int(self.config.get("display_index", 0))
        draw_mouse = 1 if self.config.get("draw_mouse", True) else 0
        enc_preset = str(self.config.get("encoder_preset", "speed")).strip().lower()
        if enc_preset not in ("speed", "balanced", "quality"):
            enc_preset = "speed"
        encoder = force_encoder or self._resolved_encoder()
        backend = force_backend or self._resolved_capture_backend()
        use_zero_copy = allow_zero_copy and self._can_use_zero_copy(encoder, backend, resolution)

        # Hardware encoders natively consume NV12 without an extra internal yuv420p->nv12 pass
        sw_pix_fmt = "nv12" if encoder in ("h264_amf", "h264_nvenc", "h264_qsv") else "yuv420p"

        # Global options ONLY before inputs (never put -threads before -i)
        cmd: list[str] = [ffmpeg, "-y", "-hide_banner", "-loglevel", "warning"]
        if use_zero_copy and backend == "ddagrab":
            cmd.extend(["-init_hw_device", "d3d11va=hw", "-filter_hw_device", "hw"])

        # Input 0: Video source (always a real -i input so FFmpeg never errors with missing input)
        if IS_WINDOWS and backend == "vsrc_amf" and use_zero_copy:
            amf_src = f"vsrc_amf=monitor_index={display_idx}:framerate={fps}:duplicate_output=1:capture_mode=keep_framerate"
            if self.capabilities.get("supports_vpp_amf"):
                if resolution != "native" and "x" in resolution:
                    w, h = resolution.split("x", 1)
                    amf_src += f",vpp_amf=w={w}:h={h}:format=nv12"
                else:
                    amf_src += ",vpp_amf=format=nv12"
            cmd.extend(["-f", "lavfi", "-i", amf_src])
        elif IS_WINDOWS and backend == "ddagrab" and use_zero_copy:
            if self.capabilities.get("supports_scale_d3d11"):
                dd_zc = f"ddagrab=output_idx={display_idx}:framerate={fps}:dup_frames=1:draw_mouse={draw_mouse}:output_fmt=bgra"
                if resolution != "native" and "x" in resolution:
                    w, h = resolution.split("x", 1)
                    dd_zc += f",scale_d3d11=width={w}:height={h}:format=nv12"
                else:
                    dd_zc += ",scale_d3d11=format=nv12"
            else:
                dd_zc = f"ddagrab=output_idx={display_idx}:framerate={fps}:dup_frames=1:draw_mouse={draw_mouse}"
            cmd.extend(["-f", "lavfi", "-i", dd_zc])
        elif IS_WINDOWS and backend == "gfxcapture" and use_zero_copy:
            # Omit redundant vf_fps inside lavfi so WGC D3D11 frame pool is never starved; output -fps_mode cfr handles CFR once
            gfx_opts = f"monitor_idx={display_idx}:max_framerate={fps}:capture_cursor={draw_mouse}"
            if resolution != "native" and "x" in resolution:
                w, h = resolution.split("x", 1)
                gfx_opts += f":width={w}:height={h}:resize_mode=scale_aspect"
            gfx_zc = f"gfxcapture={gfx_opts}"
            cmd.extend(["-f", "lavfi", "-i", gfx_zc])
        elif IS_WINDOWS and backend == "ddagrab":
            dd_src = f"ddagrab=output_idx={display_idx}:framerate={fps}:dup_frames=1:draw_mouse={draw_mouse}:output_fmt=bgra,hwdownload,format=bgra"
            if resolution != "native" and "x" in resolution:
                w, h = resolution.split("x", 1)
                dd_src += f",scale={w}:{h}:flags=fast_bilinear:out_color_matrix=bt709:out_range=tv"
            else:
                dd_src += ",scale=out_color_matrix=bt709:out_range=tv"
            dd_src += f",format={sw_pix_fmt}"
            cmd.extend(["-f", "lavfi", "-i", dd_src])
        elif IS_WINDOWS and backend == "gfxcapture":
            gfx_opts = f"monitor_idx={display_idx}:max_framerate={fps}:capture_cursor={draw_mouse}"
            if resolution != "native" and "x" in resolution:
                w, h = resolution.split("x", 1)
                gfx_opts += f":width={w}:height={h}:resize_mode=scale_aspect"
            gfx_src = f"gfxcapture={gfx_opts},hwdownload,format=bgra,scale=out_color_matrix=bt709:out_range=tv,format={sw_pix_fmt}"
            cmd.extend(["-f", "lavfi", "-i", gfx_src])
        elif IS_WINDOWS:
            backend = "gdigrab"
            cmd.extend(["-f", "gdigrab", "-framerate", str(fps), "-draw_mouse", str(draw_mouse), "-i", "desktop"])
        else:
            cmd.extend(["-f", "lavfi", "-i", f"testsrc2=size=1280x720:rate={fps}"])

        # Inputs 1..N: Audio channels (Game, Discord Chat, Mic)
        # Keep -sample_rate and -ch_layout (NEVER -thread_queue_size, -ac, or -ar before raw PCM pipe -i)
        audio_indices: list[tuple[int, float, str]] = []
        next_input = 1
        for a_in in audio_inputs:
            if a_in["kind"] == "pipe":
                cmd.extend([
                    "-f", a_in["fmt"],
                    "-sample_rate", str(a_in["rate"]),
                    "-ch_layout", _pcm_ch_layout(a_in["channels"]),
                    "-i", a_in["pipe_name"],
                ])
            else:
                cmd.extend([
                    "-f", "dshow",
                    "-audio_buffer_size", "50",
                    "-i", f"audio={a_in['name']}",
                ])
            ch_label = str(a_in.get("label") or ("mic" if "mic" in str(a_in.get("pipe_name", "")).lower() else ("game" if "game" in str(a_in.get("pipe_name", "")).lower() else "")))
            audio_indices.append((next_input, float(a_in.get("volume", 1.0)), ch_label))
            next_input += 1

        # Build optional audio filtergraph (with optional Mic Voice Boost & Game Auto-Ducking)
        mic_boost = bool(self.config.get("mic_voice_boost", True))
        duck_game = bool(self.config.get("duck_game_on_mic", False))
        audio_map: str | None = None
        filter_chains: list[str] = []
        if len(audio_indices) == 1:
            idx, vol, ch_label = audio_indices[0]
            if ch_label == "mic" and mic_boost:
                filter_chains.append(
                    f"[{idx}:a]highpass=f=80,acompressor=threshold=-24dB:ratio=4:attack=10:release=150:makeup=8dB,volume={vol:.2f},aformat=sample_rates=48000:channel_layouts=stereo,asetpts=PTS-STARTPTS[aout]"
                )
                audio_map = "[aout]"
            elif abs(vol - 1.0) > 0.01:
                filter_chains.append(f"[{idx}:a]volume={vol:.2f},aformat=sample_rates=48000:channel_layouts=stereo,asetpts=PTS-STARTPTS[aout]")
                audio_map = "[aout]"
            else:
                filter_chains.append(f"[{idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,asetpts=PTS-STARTPTS[aout]")
                audio_map = "[aout]"
        elif len(audio_indices) >= 2:
            mix_labels: list[str] = []
            game_pos: int | None = None
            mic_pos: int | None = None
            for pos, (idx, vol, ch_label) in enumerate(audio_indices):
                lbl = f"ach{pos}"
                if ch_label == "game" and game_pos is None:
                    game_pos = pos
                elif ch_label == "mic" and mic_pos is None:
                    mic_pos = pos
                if ch_label == "mic" and mic_boost:
                    filter_chains.append(
                        f"[{idx}:a]highpass=f=80,acompressor=threshold=-24dB:ratio=4:attack=10:release=150:makeup=8dB,volume={vol:.2f},aformat=sample_rates=48000:channel_layouts=stereo,asetpts=PTS-STARTPTS[{lbl}]"
                    )
                else:
                    filter_chains.append(
                        f"[{idx}:a]volume={vol:.2f},aformat=sample_rates=48000:channel_layouts=stereo,asetpts=PTS-STARTPTS[{lbl}]"
                    )
                mix_labels.append(f"[{lbl}]")

            if duck_game and game_pos is not None and mic_pos is not None:
                game_lbl = f"ach{game_pos}"
                mic_lbl = f"ach{mic_pos}"
                filter_chains.append(f"[{mic_lbl}]asplit=2[{mic_lbl}_mix][{mic_lbl}_sc]")
                filter_chains.append(
                    f"[{game_lbl}][{mic_lbl}_sc]sidechaincompress=threshold=0.03:ratio=4:attack=15:release=350:makeup=1[{game_lbl}_duck]"
                )
                mix_labels[game_pos] = f"[{game_lbl}_duck]"
                mix_labels[mic_pos] = f"[{mic_lbl}_mix]"

            filter_chains.append(
                f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=longest:dropout_transition=0:normalize=0[aout]"
            )
            filter_chains.append("[aout]alimiter=limit=0.95:attack=5:release=50:level=disabled:latency=1[aout_lim]")
            audio_map = "[aout_lim]"

        if filter_chains:
            cmd.extend(["-filter_complex", ";".join(filter_chains)])

        # Map video (input 0)
        cmd.extend(["-map", "0:v"])
        if IS_WINDOWS and backend == "gdigrab":
            if resolution != "native" and "x" in resolution:
                w, h = resolution.split("x", 1)
                cmd.extend(["-vf", f"scale={w}:{h}:flags=fast_bilinear:out_color_matrix=bt709:out_range=tv,format={sw_pix_fmt}"])
            else:
                cmd.extend(["-vf", f"scale=out_color_matrix=bt709:out_range=tv,format={sw_pix_fmt}"])

        # Map audio if configured
        if audio_map:
            cmd.extend(["-map", audio_map, "-c:a", "aac", "-b:a", f"{audio_bitrate}k", "-ac", "2", "-ar", "48000"])

        # Enforce strict Constant Frame Rate (CFR) so Discord & web players never stutter on VFR timestamps
        cmd.extend(["-fps_mode", "cfr", "-r", str(fps)])

        gop = str(max(fps, 30))
        if encoder == "h264_amf":
            amf_quality = _ENCODER_PRESET_MAP["h264_amf"][enc_preset]
            amf_level = "5.2" if fps > 60 else ("4.2" if resolution in ("1920x1080", "1280x720") else "5.1")
            cmd.extend([
                "-c:v", "h264_amf",
                "-usage", "transcoding",
                "-quality", amf_quality,
                "-profile:v", "high",
                "-level:v", amf_level,
                "-bf", "0",
                "-async_depth", "2",
                "-frame_skipping", "0",
                "-enforce_hrd", "0",
                "-filler_data", "0",
                "-preanalysis", "0",
                "-vbaq", "0",
                "-rc", "vbr_peak",
                "-b:v", f"{bitrate}k",
                "-maxrate", f"{int(bitrate * 2)}k",
                "-bufsize", f"{bitrate * 2}k",
                "-g", gop,
                "-header_spacing", gop,
                "-colorspace", "bt709",
                "-color_primaries", "bt709",
                "-color_trc", "bt709",
                "-color_range", "tv",
            ])
            if not use_zero_copy:
                cmd.extend(["-pix_fmt", sw_pix_fmt])
        elif encoder == "h264_nvenc":
            nv_preset = _ENCODER_PRESET_MAP["h264_nvenc"][enc_preset]
            cmd.extend([
                "-c:v", "h264_nvenc",
                "-preset", nv_preset,
                "-tune", "ll",
                "-bf", "0",
                "-rc-lookahead", "0",
                "-b:v", f"{bitrate}k",
                "-maxrate", f"{int(bitrate * 1.25)}k",
                "-g", gop,
            ])
            if not use_zero_copy:
                cmd.extend(["-pix_fmt", sw_pix_fmt])
        elif encoder == "h264_qsv":
            qsv_preset = _ENCODER_PRESET_MAP["h264_qsv"][enc_preset]
            cmd.extend([
                "-c:v", "h264_qsv",
                "-preset", qsv_preset,
                "-bf", "0",
                "-b:v", f"{bitrate}k",
                "-g", gop,
            ])
            if not use_zero_copy:
                cmd.extend(["-pix_fmt", sw_pix_fmt])
        else:
            x264_preset = _ENCODER_PRESET_MAP["libx264"][enc_preset]
            cmd.extend([
                "-c:v", "libx264",
                "-preset", x264_preset,
                "-tune", "zerolatency",
                "-b:v", f"{bitrate}k",
                "-maxrate", f"{int(bitrate * 1.25)}k",
                "-bufsize", f"{bitrate * 2}k",
                "-g", gop,
                "-keyint_min", gop,
                "-sc_threshold", "0",
                "-pix_fmt", "yuv420p",
            ])

        cmd.extend(output_args)
        return cmd, use_zero_copy, backend

    def _launch_capture(
        self, output_args: list[str]
    ) -> tuple[subprocess.Popen | None, list[WasapiPipeStream], bool, str, str, str]:
        """Launch FFmpeg + WASAPI streams with a 3-tier automatic fallback ladder."""
        pref_backend = self._resolved_capture_backend()
        pref_encoder = self._resolved_encoder()

        resolution = str(self.config.get("resolution", "native"))
        attempts: list[tuple[str | None, bool, str | None]] = []

        is_auto_mode = str(self.config.get("capture_backend", "auto")) == "auto"

        def _add_attempt(b: str | None, zc: bool, enc: str | None) -> None:
            if is_auto_mode and b in self._blacklisted_backends:
                return
            tup = (b, zc, enc)
            if tup not in attempts:
                attempts.append(tup)

        if IS_WINDOWS:
            # Build ordered GPU-first capture ladder starting with preferred backend
            if pref_backend == "vsrc_amf":
                if self._can_use_zero_copy(pref_encoder, "vsrc_amf", resolution):
                    _add_attempt("vsrc_amf", True, pref_encoder)
                if self.capabilities.get("supports_ddagrab"):
                    if self._can_use_zero_copy(pref_encoder, "ddagrab", resolution):
                        _add_attempt("ddagrab", True, pref_encoder)
                    _add_attempt("ddagrab", False, pref_encoder)
                if self.capabilities.get("supports_gfxcapture"):
                    if self._can_use_zero_copy(pref_encoder, "gfxcapture", resolution):
                        _add_attempt("gfxcapture", True, pref_encoder)
                    _add_attempt("gfxcapture", False, pref_encoder)
            elif pref_backend == "ddagrab":
                if self.capabilities.get("supports_ddagrab"):
                    if self._can_use_zero_copy(pref_encoder, "ddagrab", resolution):
                        _add_attempt("ddagrab", True, pref_encoder)
                if self.capabilities.get("supports_gfxcapture"):
                    if self._can_use_zero_copy(pref_encoder, "gfxcapture", resolution):
                        _add_attempt("gfxcapture", True, pref_encoder)
                if self.capabilities.get("supports_ddagrab"):
                    _add_attempt("ddagrab", False, pref_encoder)
                if self.capabilities.get("supports_gfxcapture"):
                    _add_attempt("gfxcapture", False, pref_encoder)
            elif pref_backend == "gfxcapture":
                # Try all true Zero-Copy GPU paths first so fullscreen 99% GPU games never stall on PCIe hwdownload
                if self.capabilities.get("supports_gfxcapture"):
                    if self._can_use_zero_copy(pref_encoder, "gfxcapture", resolution):
                        _add_attempt("gfxcapture", True, pref_encoder)
                if pref_encoder == "h264_amf" and self._can_use_zero_copy(pref_encoder, "vsrc_amf", resolution):
                    _add_attempt("vsrc_amf", True, pref_encoder)
                if self.capabilities.get("supports_ddagrab"):
                    if self._can_use_zero_copy(pref_encoder, "ddagrab", resolution):
                        _add_attempt("ddagrab", True, pref_encoder)
                if self.capabilities.get("supports_gfxcapture"):
                    _add_attempt("gfxcapture", False, pref_encoder)
                if self.capabilities.get("supports_ddagrab"):
                    _add_attempt("ddagrab", False, pref_encoder)
            else:
                _add_attempt(pref_backend, False, pref_encoder)

            _add_attempt("gdigrab", False, pref_encoder)
            if pref_encoder != "libx264":
                _add_attempt("gdigrab", False, "libx264")
        else:
            _add_attempt(pref_backend, False, pref_encoder)
            if pref_encoder != "libx264":
                _add_attempt(pref_backend, False, "libx264")

        cache_key = (pref_backend, pref_encoder, resolution, bool(self.config.get("zero_copy_gpu", True)))
        if self._last_working_key == cache_key and self._last_working_attempt in attempts:
            attempts.remove(self._last_working_attempt)
            attempts.insert(0, self._last_working_attempt)

        last_err = "Failed to initialize capture pipeline."
        for backend_try, allow_zc, enc_try in attempts:
            audio_inputs, audio_streams, a_err = self._open_audio_channels()
            if a_err:
                return None, [], False, pref_backend, pref_encoder, a_err

            used_encoder = enc_try or pref_encoder
            try:
                cmd, used_zc, used_backend = self._build_capture_cmd(
                    output_args,
                    audio_inputs,
                    allow_zero_copy=allow_zc,
                    force_backend=backend_try,
                    force_encoder=enc_try,
                )
            except Exception as exc:
                _stop_audio_streams(audio_streams)
                return None, [], False, pref_backend, used_encoder, str(exc)

            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    creationflags=self._spawn_flags(),
                )
            except Exception as exc:
                _stop_audio_streams(audio_streams)
                return None, [], False, pref_backend, used_encoder, str(exc)

            stderr_buf: deque[str] = deque(maxlen=200)
            def _drain(pipe, buf: deque[str]) -> None:
                try:
                    for raw_line in iter(pipe.readline, b""):
                        line = raw_line.decode("utf-8", errors="ignore").rstrip()
                        if line:
                            buf.append(line)
                except Exception:
                    pass
                finally:
                    try:
                        pipe.close()
                    except Exception:
                        pass

            drain_t = threading.Thread(target=_drain, args=(proc.stderr, stderr_buf), daemon=True)
            drain_t.start()

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                time.sleep(0.15)

            if proc.poll() is None:
                self._last_working_key = cache_key
                self._last_working_attempt = (backend_try, allow_zc, enc_try)
                proc._clipdeck_stderr = stderr_buf  # type: ignore[attr-defined]
                return proc, audio_streams, used_zc, used_backend, used_encoder, ""

            _stop_audio_streams(audio_streams)
            drain_t.join(timeout=0.5)
            stderr_txt = "\n".join(list(stderr_buf)).strip()
            _write_ffmpeg_debug_log(cmd, stderr_txt)
            last_err = _extract_meaningful_ffmpeg_error(stderr_txt, "Capture failed to start.")

        return None, [], False, pref_backend, pref_encoder, last_err

    def start_buffer(self, _expected_gen: int | None = None) -> dict[str, Any]:
        with self._lock:
            if _expected_gen is not None and self._buffer_gen != _expected_gen:
                return {"ok": False, "error": "Instant Replay buffer start was superseded."}
            if self._buffer_proc and self._buffer_proc.poll() is None:
                return {"ok": True, "message": "Instant Replay buffer is already running."}
            if self._starting_buffer:
                return {"ok": False, "error": "Instant Replay buffer is already starting."}
            self._starting_buffer = True
            my_gen = self._buffer_gen
            self._last_error = ""
            self._buffer_dir.mkdir(parents=True, exist_ok=True)
            replay_sec = max(15, int(self.config.get("replay_seconds", 60)))
            seg_sec = max(2, int(self.config.get("segment_seconds", 5)))
            wrap_count = max(16, math.ceil(replay_sec / seg_sec) + 12, math.ceil(replay_sec / max(1.0, seg_sec * 0.6)) + 8)

            seg_pattern = str(self._buffer_dir / "seg_%03d.ts")
            seg_list = str(self._buffer_dir / "segments.txt")
            output_args = [
                "-f", "segment",
                "-segment_time", str(seg_sec),
                "-segment_wrap", str(wrap_count),
                "-segment_format", "mpegts",
                "-segment_list", seg_list,
                "-segment_list_size", str(wrap_count),
                "-segment_list_type", "flat",
                "-reset_timestamps", "0",
                seg_pattern,
            ]

        proc: subprocess.Popen | None = None
        streams: list[WasapiPipeStream] = []
        used_zc = False
        used_backend = "auto"
        used_encoder = "auto"
        err = ""
        launched_ok = False
        try:
            with self._save_lock:
                try:
                    (self._buffer_dir / "segments.txt").unlink(missing_ok=True)
                except OSError:
                    pass
                for seg in self._buffer_dir.glob("seg_*.ts"):
                    try:
                        seg.unlink(missing_ok=True)
                    except OSError:
                        pass
            proc, streams, used_zc, used_backend, used_encoder, err = self._launch_capture(output_args)
            launched_ok = True
        finally:
            if not launched_ok:
                with self._lock:
                    self._starting_buffer = False

        cancelled = False
        need_restart = False
        with self._lock:
            self._starting_buffer = False
            if self._buffer_gen != my_gen:
                cancelled = True
                self._restart_pending = False
            elif not proc:
                self._restart_pending = False
                self._last_error = err
                return {"ok": False, "error": err}
            else:
                self._buffer_proc = proc
                self._buffer_stderr = getattr(proc, "_clipdeck_stderr", deque(maxlen=200))
                self._buffer_started_at = time.time()
                self._buffer_audio_streams = streams
                self._active_zero_copy = used_zc
                self._active_backend_used = used_backend
                self._active_encoder_used = used_encoder
                self._active_replay_seconds = replay_sec
                self._active_segment_seconds = seg_sec
                if self._restart_pending:
                    self._restart_pending = False
                    need_restart = True

        if cancelled:
            _stop_ffmpeg_and_audio(proc, streams)
            return {"ok": False, "error": "Instant Replay buffer start was cancelled."}
        if need_restart:
            self.stop_buffer()
            return self.start_buffer(_expected_gen=my_gen + 1)

        self._start_buffer_watchdog(my_gen)
        mode_note = f" ({used_backend}{' Zero-Copy' if used_zc else ''})"
        ch_note = f" + {len(streams)} audio ch" if streams else ""
        return {"ok": True, "message": f"Instant Replay buffer started{mode_note}{ch_note}."}

    def stop_buffer(self, _keep_blacklist: bool = False) -> dict[str, Any]:
        self._watchdog_stop.set()
        with self._lock:
            self._buffer_gen += 1
            proc = self._buffer_proc
            streams = self._buffer_audio_streams
            self._buffer_proc = None
            self._buffer_started_at = None
            self._buffer_audio_streams = []
            self._active_zero_copy = False
            if not _keep_blacklist:
                self._blacklisted_backends.clear()
                self._watchdog_recovery_count = 0

        _stop_ffmpeg_and_audio(proc, streams)

        with self._save_lock:
            try:
                (self._buffer_dir / "segments.txt").unlink(missing_ok=True)
            except OSError:
                pass
            for seg in self._buffer_dir.glob("seg_*.ts"):
                try:
                    seg.unlink(missing_ok=True)
                except OSError:
                    pass
        return {"ok": True, "message": "Instant Replay buffer stopped."}

    def restart_buffer_if_running(self) -> bool:
        """If the replay buffer is currently running or starting, cleanly restart it with updated config."""
        with self._restart_lock:
            with self._lock:
                if self._starting_buffer:
                    self._restart_pending = True
                    return True
                running = self._buffer_proc is not None and self._buffer_proc.poll() is None
                cur_gen = self._buffer_gen
            if not running:
                return False
            self.stop_buffer()
            res = self.start_buffer(_expected_gen=cur_gen + 1)
            return bool(res.get("ok"))

    def _is_segment_black(self, seg_path: Path) -> bool | None:
        """Sample up to 3 frames across a closed segment at 32x18 gray. True only if ALL sampled frames are near-black."""
        ffmpeg = self.capabilities.get("ffmpeg_path")
        if not ffmpeg or not seg_path.is_file():
            return None
        try:
            res = subprocess.run(
                [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(seg_path),
                    "-vf",
                    "fps=0.6,scale=32:18,format=gray",
                    "-frames:v",
                    "3",
                    "-f",
                    "rawvideo",
                    "-",
                ],
                capture_output=True,
                timeout=5,
                creationflags=CREATE_NO_WINDOW if IS_WINDOWS else 0,
            )
            data = res.stdout
            if not data or len(data) < 100:
                return None
            return max(data) <= 18
        except Exception:
            return None

    def _start_buffer_watchdog(self, expected_gen: int) -> None:
        """Monitor the active replay buffer for silent stalls or black-screen capture dropouts."""
        if not IS_WINDOWS:
            return
        self._watchdog_stop.set()
        stop_ev = threading.Event()
        self._watchdog_stop = stop_ev
        t = threading.Thread(
            target=self._buffer_watchdog_loop,
            args=(expected_gen, stop_ev),
            daemon=True,
            name="ClipDeckBufferWatchdog",
        )
        self._watchdog_thread = t
        t.start()

    def _buffer_watchdog_loop(self, expected_gen: int, stop_ev: threading.Event) -> None:
        consecutive_black = 0
        last_checked_key: tuple[str, float] | None = None
        while not stop_ev.wait(10.0):
            with self._lock:
                if self._buffer_gen != expected_gen:
                    return
                proc = self._buffer_proc
                started_at = self._buffer_started_at or 0.0
                seg_sec = max(2, int(self._active_segment_seconds or 5))
                active_backend = self._active_backend_used
            if proc is None:
                return
            if proc.poll() is not None:
                self._recover_buffer(
                    expected_gen,
                    active_backend,
                    "Capture process exited unexpectedly; restarting buffer",
                    is_black_screen=False,
                    blacklist_video=False,
                )
                return

            now = time.time()
            # 0. Audio stream liveness check: if a WASAPI pipe died (e.g., AUDCLNT_E_DEVICE_INVALIDATED after reboot),
            # restart cleanly without blacklisting the GPU video backend so clips never go silent.
            with self._lock:
                audio_streams_snap = list(self._buffer_audio_streams)
            if audio_streams_snap and now - started_at >= 6.0:
                if any(not getattr(s, "is_alive", True) for s in audio_streams_snap):
                    self._recover_buffer(
                        expected_gen,
                        active_backend,
                        "Audio capture stream disconnected; reconnecting audio",
                        is_black_screen=False,
                        blacklist_video=False,
                    )
                    return

            # Give the buffer enough time to write at least 2 segments before checking video health
            if now - started_at < max(16.0, seg_sec * 3.0):
                continue

            seg_entries: list[tuple[float, Path]] = []
            for p in self._buffer_dir.glob("seg_*.ts"):
                try:
                    st = p.stat()
                    if p.is_file() and st.st_size > 1024:
                        seg_entries.append((st.st_mtime, p))
                except OSError:
                    continue
            seg_entries.sort(key=lambda item: item[0])

            # 1. Stall detection: restart same backend without blacklisting (static screens should never drop to gdigrab)
            stall_limit = max(35.0, seg_sec * 6.0)
            if not seg_entries or (now - seg_entries[-1][0]) > stall_limit:
                self._recover_buffer(
                    expected_gen,
                    active_backend,
                    "Buffer stalled (no new segments written)",
                    is_black_screen=False,
                    blacklist_video=False,
                )
                return

            # 2. Black-screen detection on the newest CLOSED segment only
            if len(seg_entries) < 2:
                continue
            closed_entry = seg_entries[-2]
            seg_key = (closed_entry[1].name, round(closed_entry[0], 1))
            if seg_key == last_checked_key:
                continue
            last_checked_key = seg_key

            is_black = self._is_segment_black(closed_entry[1])
            if is_black is True:
                consecutive_black += 1
            else:
                consecutive_black = 0
                if is_black is False and now - started_at >= 120.0:
                    with self._lock:
                        self._watchdog_recovery_count = 0
                        self._blacklisted_backends.clear()

            # Require 4 consecutive all-black segments (~20-40s) so game loading screens / Alt-Tab never false-trigger
            if consecutive_black >= 4:
                restarted = self._recover_buffer(
                    expected_gen,
                    active_backend,
                    f"Sustained black-screen capture detected on {active_backend}; rotating capture backend",
                    is_black_screen=True,
                    blacklist_video=True,
                )
                if restarted:
                    return
                consecutive_black = 0

    def _recover_buffer(
        self,
        expected_gen: int,
        failed_backend: str,
        reason: str,
        is_black_screen: bool = False,
        blacklist_video: bool = False,
    ) -> bool:
        with self._restart_lock:
            with self._lock:
                if self._buffer_gen != expected_gen:
                    return False
                cfg_backend = str(self.config.get("capture_backend", "auto"))
                max_recoveries = 3 if cfg_backend == "auto" else 2
                # Never auto-blacklist all GPU backends down into CPU gdigrab (which causes 3-5 FPS slideshows at 1440p)
                if blacklist_video and cfg_backend == "auto" and failed_backend in ("vsrc_amf", "ddagrab", "gfxcapture"):
                    gpu_candidates = [
                        b for b in ("gfxcapture", "ddagrab")
                        if self.capabilities.get(f"supports_{b}") and b not in self._blacklisted_backends and b != failed_backend
                    ]
                    if gpu_candidates:
                        self._blacklisted_backends.add(failed_backend)
                exhausted = self._watchdog_recovery_count >= max_recoveries
                if exhausted:
                    self._last_error = f"Buffer watchdog limit reached ({reason})."
                    _write_ffmpeg_debug_log(["watchdog"], self._last_error)
                else:
                    self._watchdog_recovery_count += 1
                    self._last_error = f"Auto-restarted replay buffer: {reason}"
            if exhausted:
                if not is_black_screen:
                    self.stop_buffer(_keep_blacklist=False)
                return False
            _write_ffmpeg_debug_log(["watchdog"], reason)
            self.stop_buffer(_keep_blacklist=True)
            res = self.start_buffer(_expected_gen=expected_gen + 1)
            return bool(res.get("ok"))

    def save_replay(self) -> dict[str, Any]:
        """Stitch the active ring buffer segments and hard-trim to strictly replay_seconds."""
        ffmpeg = self.capabilities.get("ffmpeg_path")
        if not ffmpeg:
            return self._fail("FFmpeg not found.")

        with self._lock:
            buf_alive = self._buffer_proc is not None and self._buffer_proc.poll() is None

        if not buf_alive:
            return self._fail("Instant Replay buffer is not running. Start the buffer first.")

        if not self._save_lock.acquire(blocking=False):
            return self._fail("Already saving a replay clip, please wait a moment.")
        try:
            res = self._save_replay_locked(ffmpeg)
            if not res.get("ok") and res.get("error"):
                with self._lock:
                    self._last_error = str(res["error"])
            return res
        finally:
            self._save_lock.release()

    def _save_replay_locked(self, ffmpeg: str) -> dict[str, Any]:
        with self._lock:
            replay_sec = max(15, int(self._active_replay_seconds or self.config.get("replay_seconds", 60)))
            seg_sec = max(2, int(self._active_segment_seconds or self.config.get("segment_seconds", 5)))
            active_enc = self._active_encoder_used

        min_needed = math.ceil(replay_sec / seg_sec) + 1
        take_count = max(6, math.ceil(replay_sec / seg_sec) + 6, math.ceil(replay_sec / max(1.0, seg_sec * 0.6)) + 2)

        # Prefer FFmpeg's segments.txt manifest (exact chronological order of closed segments)
        segs: list[Path] = []
        seg_list_file = self._buffer_dir / "segments.txt"
        if seg_list_file.is_file():
            try:
                seen_names: set[str] = set()
                for raw_line in seg_list_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                    name = raw_line.strip()
                    if not name or name in seen_names:
                        continue
                    candidate = (self._buffer_dir / name) if not Path(name).is_absolute() else Path(name)
                    try:
                        if candidate.is_file() and candidate.stat().st_size > 1024:
                            segs.append(candidate)
                            seen_names.add(name)
                    except OSError:
                        continue
            except OSError:
                segs = []

        if not segs:
            seg_entries: list[tuple[int, float, Path]] = []
            for p in self._buffer_dir.glob("seg_*.ts"):
                try:
                    st = p.stat()
                    if p.is_file() and st.st_size > 1024:
                        seg_entries.append((st.st_mtime_ns, st.st_mtime, p))
                except OSError:
                    continue
            seg_entries.sort(key=lambda item: item[0])
            if not seg_entries:
                return {"ok": False, "error": "Buffer is warming up (wait a few seconds for the first segment)."}
            # Exclude the single newest segment if actively being written (<0.5s old) when enough closed segments exist
            if len(seg_entries) > min_needed and (time.time() - seg_entries[-1][1]) < 0.5:
                seg_entries = seg_entries[:-1]
            segs = [p for _, _, p in seg_entries]

        if not segs:
            return {"ok": False, "error": "Buffer is warming up (wait a few seconds for the first segment)."}
        selected = segs[-take_count:]

        game_name = get_active_window_title()
        uid = uuid.uuid4().hex[:6]
        out_path = self._build_output_path(game_name, is_recording=False)
        tmp_out = out_path.parent / f".tmp_{out_path.stem}_{uid}.mp4"

        with tempfile.TemporaryDirectory(prefix="clipdeck_save_") as td:
            td_path = Path(td)
            concat_lines: list[str] = []
            for idx, seg in enumerate(selected):
                dst = td_path / f"s_{idx:03d}.ts"
                try:
                    shutil.copy2(seg, dst)
                    escaped = str(dst.resolve()).replace("'", "'\\''")
                    concat_lines.append(f"file '{escaped}'")
                except OSError:
                    continue

            if not concat_lines:
                return {"ok": False, "error": "Could not read buffer segments."}

            list_file = td_path / "concat.txt"
            list_file.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

            cmd = [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-probesize",
                "10M",
                "-analyzeduration",
                "10M",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(list_file),
                "-map",
                "0:v:0",
                "-map",
                "0:a?",
                "-c",
                "copy",
                "-avoid_negative_ts",
                "make_zero",
                "-movflags",
                "+faststart",
                str(tmp_out),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=60, creationflags=self._spawn_flags())
            if res.returncode != 0 or not tmp_out.is_file():
                tmp_out.unlink(missing_ok=True)
                return {"ok": False, "error": (res.stderr or "Failed to save replay").strip()[-300:]}

        concat_probe = self.media.probe(tmp_out)
        concat_dur = float(concat_probe.get("duration") or 0.0)
        if concat_dur > replay_sec + 0.15:
            # Snap trim_start onto the 1-second GOP grid so stream-copy lands cleanly on a keyframe
            trim_start = float(math.floor(max(0.0, concat_dur - replay_sec)))
            tmp_trimmed = out_path.parent / f".tmp_tail_{out_path.stem}_{uid}.mp4"
            trim_cmd = [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{trim_start:.3f}",
                "-i",
                str(tmp_out),
                "-map",
                "0:v:0",
                "-map",
                "0:a?",
                "-c",
                "copy",
                "-avoid_negative_ts",
                "make_zero",
                "-movflags",
                "+faststart",
                str(tmp_trimmed),
            ]
            t_res = subprocess.run(trim_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, creationflags=self._spawn_flags())
            use_trimmed = False
            min_valid_dur = max(0.5, replay_sec - 2.0)
            if t_res.returncode == 0 and tmp_trimmed.is_file() and tmp_trimmed.stat().st_size > 1024:
                t_dur = float(self.media.probe(tmp_trimmed).get("duration") or 0.0)
                if min_valid_dur <= t_dur <= replay_sec + 1.05:
                    use_trimmed = True

            if not use_trimmed:
                # Safety net: frame-accurately encode the exact tail window with strict CFR & clean audio clock
                tmp_trimmed.unlink(missing_ok=True)
                fps_val = int(self.config.get("fps", 60))
                gop_val = str(max(fps_val, 30))
                amf_lvl = _select_h264_level(
                    int(concat_probe.get("width") or 1920),
                    int(concat_probe.get("height") or 1080),
                    float(fps_val),
                )
                avail_encoders = set(self.capabilities.get("encoders") or [])
                pref_hw = active_enc if active_enc in ("h264_amf", "h264_nvenc", "h264_qsv") else self._resolved_encoder()
                tail_encoders: list[str] = []
                if pref_hw in ("h264_amf", "h264_nvenc", "h264_qsv") and pref_hw in avail_encoders:
                    tail_encoders.append(pref_hw)
                tail_encoders.append("libx264")

                for t_enc in tail_encoders:
                    tmp_trimmed.unlink(missing_ok=True)
                    if t_enc == "h264_amf":
                        v_args = [
                            "-c:v", "h264_amf", "-usage", "transcoding", "-quality", "speed",
                            "-profile:v", "high", "-level:v", amf_lvl, "-bf", "0",
                            "-frame_skipping", "0", "-enforce_hrd", "0", "-filler_data", "0",
                            "-preanalysis", "0", "-vbaq", "0", "-g", gop_val,
                            "-rc", "cqp", "-qp_i", "20", "-qp_p", "20", "-pix_fmt", "nv12",
                            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv",
                        ]
                    elif t_enc == "h264_nvenc":
                        v_args = ["-c:v", "h264_nvenc", "-preset", "p1", "-bf", "0", "-g", gop_val, "-cq", "20", "-pix_fmt", "yuv420p"]
                    elif t_enc == "h264_qsv":
                        v_args = ["-c:v", "h264_qsv", "-preset", "veryfast", "-bf", "0", "-g", gop_val, "-global_quality", "20", "-pix_fmt", "nv12"]
                    else:
                        v_args = ["-threads", "4", "-c:v", "libx264", "-preset", "ultrafast", "-bf", "0", "-g", gop_val, "-crf", "20", "-pix_fmt", "yuv420p"]

                    exact_trim_start = max(0.0, concat_dur - replay_sec)
                    re_cmd = [
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-ss", f"{exact_trim_start:.3f}",
                        "-i", str(tmp_out),
                        "-fps_mode", "cfr", "-r", str(fps_val),
                        *v_args,
                        "-af", "aresample=async=1:first_pts=0",
                        "-c:a", "aac",
                        "-b:a", "192k",
                        "-ar", "48000",
                        "-ac", "2",
                        "-avoid_negative_ts", "make_zero",
                        "-shortest",
                        "-movflags", "+faststart",
                        str(tmp_trimmed),
                    ]
                    r_res = subprocess.run(re_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, creationflags=self._spawn_flags())
                    if r_res.returncode == 0 and tmp_trimmed.is_file() and tmp_trimmed.stat().st_size > 1024:
                        use_trimmed = True
                        break

            if use_trimmed:
                tmp_out.unlink(missing_ok=True)
                self.media._safe_replace(tmp_trimmed, out_path)
            else:
                tmp_trimmed.unlink(missing_ok=True)
                self.media._safe_replace(tmp_out, out_path)
        else:
            self.media._safe_replace(tmp_out, out_path)

        probe_info = self.media.probe(out_path)
        clip = self.library.upsert_clip(
            out_path,
            probe_info=probe_info,
            title=f"{game_name} {datetime.now().strftime('%H:%M:%S')}",
            game=game_name,
            category="clip",
        )
        self.media.ensure_thumbnail(clip["id"], out_path, clip.get("duration", 0.0))
        with self._lock:
            self._last_saved_clip = clip
            self._last_error = ""

        self._enforce_storage_cap(exclude_clip_id=clip["id"])
        self._play_cue("save")

        return {"ok": True, "clip": clip}

    def start_manual_recording(self) -> dict[str, Any]:
        with self._lock:
            if self._manual_proc and self._manual_proc.poll() is None:
                return {"ok": True, "message": "Already recording."}
            if self._starting_manual:
                return {"ok": True, "message": "Manual recording is already starting."}
            self._starting_manual = True
            my_gen = self._manual_gen

            self._last_error = ""
            game_name = get_active_window_title()
            out_path = self._build_output_path(game_name, is_recording=True)
            tmp_path = out_path.parent / f".tmp_{out_path.name}"
            output_args = ["-movflags", "+frag_keyframe+empty_moov", str(tmp_path)]

        proc: subprocess.Popen | None = None
        streams: list[WasapiPipeStream] = []
        used_zc = False
        used_backend = "auto"
        used_encoder = "auto"
        err = ""
        launched_ok = False
        try:
            proc, streams, used_zc, used_backend, used_encoder, err = self._launch_capture(output_args)
            launched_ok = True
        finally:
            if not launched_ok:
                with self._lock:
                    self._starting_manual = False

        cancelled = False
        with self._lock:
            self._starting_manual = False
            if self._manual_gen != my_gen:
                cancelled = True
            elif not proc:
                self._last_error = err
                return {"ok": False, "error": err}
            else:
                self._manual_proc = proc
                self._manual_started_at = time.time()
                self._manual_output = out_path
                self._manual_tmp_output = tmp_path
                self._manual_game = game_name
                self._manual_audio_streams = streams
                self._manual_stderr = getattr(proc, "_clipdeck_stderr", deque(maxlen=200))
                self._manual_zero_copy = used_zc
                self._active_backend_used = used_backend
                self._active_encoder_used = used_encoder

        if cancelled:
            _stop_ffmpeg_and_audio(proc, streams)
            tmp_path.unlink(missing_ok=True)
            return {"ok": False, "error": "Manual recording start was cancelled."}

        self._play_cue("start")
        return {"ok": True, "message": f"Recording started ({used_backend})."}

    def stop_manual_recording(self) -> dict[str, Any]:
        with self._lock:
            was_starting = self._starting_manual
            self._manual_gen += 1
            proc = self._manual_proc
            out_path = self._manual_output
            tmp_path = self._manual_tmp_output
            game_name = self._manual_game
            streams = self._manual_audio_streams
            self._manual_proc = None
            self._manual_started_at = None
            self._manual_output = None
            self._manual_tmp_output = None
            self._manual_audio_streams = []
            self._manual_zero_copy = False

        if not proc:
            if was_starting:
                return {"ok": True, "cancelled": True, "message": "Manual recording start cancelled."}
            return self._fail("No manual recording is active.")

        _stop_ffmpeg_and_audio(proc, streams)
        self._play_cue("stop")

        active_file = tmp_path if (tmp_path and tmp_path.is_file()) else out_path
        if active_file and out_path and active_file.is_file() and active_file.stat().st_size > 1024:
            self.media.remux_faststart(active_file)
            if active_file != out_path:
                self.media._safe_replace(active_file, out_path)
            probe_info = self.media.probe(out_path)
            clip = self.library.upsert_clip(
                out_path,
                probe_info=probe_info,
                title=f"{game_name} Recording {datetime.now().strftime('%H:%M')}",
                game=game_name,
                category="recording",
            )
            self.media.ensure_thumbnail(clip["id"], out_path, clip.get("duration", 0.0))
            with self._lock:
                self._last_saved_clip = clip
                self._last_error = ""
            self._enforce_storage_cap(exclude_clip_id=clip["id"])
            return {"ok": True, "clip": clip}

        if tmp_path:
            tmp_path.unlink(missing_ok=True)
        return self._fail("Recording file was empty or interrupted.")

    def toggle_manual_recording(self) -> dict[str, Any]:
        with self._lock:
            active = self._starting_manual or (self._manual_proc is not None and self._manual_proc.poll() is None)
        res = self.stop_manual_recording() if active else self.start_manual_recording()
        if not res.get("ok") and res.get("error"):
            with self._lock:
                self._last_error = str(res["error"])
        return res

    def shutdown(self) -> None:
        with self._lock:
            self._buffer_gen += 1
            self._manual_gen += 1
        self.stop_buffer()
        with self._lock:
            active = self._manual_proc is not None and self._manual_proc.poll() is None
        if active:
            self.stop_manual_recording()


def _stop_audio_streams(streams: list[WasapiPipeStream]) -> None:
    for s in streams:
        try:
            s.stop()
        except Exception:
            pass


def _stop_ffmpeg_and_audio(proc: subprocess.Popen | None, streams: list[WasapiPipeStream]) -> None:
    """Signal FFmpeg and all audio streams to stop in parallel without blocking on stuck pipes."""
    for s in streams:
        try:
            if hasattr(s, "signal_stop"):
                s.signal_stop()
            else:
                s._stop_event.set()
        except Exception:
            pass
    if proc and proc.poll() is None:
        try:
            if proc.stdin:
                proc.stdin.write(b"q\n")
                proc.stdin.flush()
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
    _stop_audio_streams(streams)


def _stop_ffmpeg_gracefully(proc: subprocess.Popen) -> None:
    try:
        if proc.stdin:
            proc.stdin.write(b"q\n")
            proc.stdin.flush()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
