"""FFmpeg/FFprobe media operations: metadata, thumbnails, fast keyframe filmstrips, trimming, exporting, and merging."""

from __future__ import annotations

import json
import os
import platform
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from .config import get_cache_dir

CREATIONFLAGS = subprocess.CREATE_NO_WINDOW if platform.system() == "Windows" else 0


def _safe_replace(src: Path, dst: Path, retries: int = 6, delay: float = 0.12) -> None:
    """Atomically replace dst with src, retrying on transient Windows file-lock races."""
    last_exc: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            os.replace(str(src), str(dst))
            return
        except (PermissionError, OSError) as exc:
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(delay)
    raise RuntimeError("File is currently open or locked by another process.") from last_exc


class MediaProcessor:
    """Handles all FFmpeg/FFprobe processing tasks for ClipDeck."""

    _safe_replace = staticmethod(_safe_replace)

    def __init__(self, ffmpeg_path: str | None, ffprobe_path: str | None, recommended_encoder: str = "libx264") -> None:
        self.ffmpeg = ffmpeg_path
        self.ffprobe = ffprobe_path
        self.recommended_encoder = recommended_encoder

    def probe(self, video_path: Path) -> dict[str, Any]:
        """Extract duration, resolution, fps, video/audio codecs, sample rate, and channels using ffprobe."""
        default_probe: dict[str, Any] = {
            "duration": 0.0,
            "width": 0,
            "height": 0,
            "fps": 0.0,
            "codec": "",
            "time_base": "",
            "pix_fmt": "",
            "has_audio": False,
            "audio_streams": 0,
            "audio_codec": "",
            "sample_rate": 0,
            "channels": 0,
        }
        if not self.ffprobe or not video_path.is_file():
            return default_probe

        try:
            res = subprocess.run(
                [
                    self.ffprobe,
                    "-v",
                    "quiet",
                    "-print_format",
                    "json",
                    "-show_format",
                    "-show_streams",
                    str(video_path),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=12,
                creationflags=CREATIONFLAGS,
            )
            data = json.loads(res.stdout or "{}")
            fmt = data.get("format", {})
            streams = data.get("streams", [])
            def _safe_float(val: Any) -> float:
                if val in (None, "", "N/A"):
                    return 0.0
                try:
                    f = float(val)
                    return f if f == f and abs(f) != float("inf") else 0.0
                except (TypeError, ValueError):
                    return 0.0

            def _safe_int(val: Any) -> int:
                return int(_safe_float(val))

            v_stream = next(
                (s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")),
                {},
            )
            a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
            has_audio = a_stream is not None

            duration = _safe_float(fmt.get("duration")) or _safe_float(v_stream.get("duration")) or (_safe_float(a_stream.get("duration")) if a_stream else 0.0)
            width = _safe_int(v_stream.get("width"))
            height = _safe_int(v_stream.get("height"))
            codec = str(v_stream.get("codec_name") or "")
            time_base = str(v_stream.get("time_base") or "")
            pix_fmt = str(v_stream.get("pix_fmt") or "")
            audio_streams = sum(1 for s in streams if s.get("codec_type") == "audio")

            audio_codec = str(a_stream.get("codec_name") or "") if a_stream else ""
            sample_rate = _safe_int(a_stream.get("sample_rate")) if a_stream else 0
            channels = _safe_int(a_stream.get("channels")) if a_stream else 0

            fps = 0.0
            for cand_fps in (v_stream.get("avg_frame_rate"), v_stream.get("r_frame_rate")):
                if cand_fps and "/" in str(cand_fps):
                    num_s, den_s = str(cand_fps).split("/", 1)
                    num_v, den_v = _safe_float(num_s), _safe_float(den_s)
                    if num_v > 0 and den_v > 0:
                        fps = round(num_v / den_v, 2)
                        break

            return {
                "duration": round(duration, 3),
                "width": width,
                "height": height,
                "fps": fps,
                "codec": codec,
                "time_base": time_base,
                "pix_fmt": pix_fmt,
                "has_audio": has_audio,
                "audio_streams": audio_streams,
                "audio_codec": audio_codec,
                "sample_rate": sample_rate,
                "channels": channels,
            }
        except Exception:
            return default_probe

    def ensure_thumbnail(self, clip_id: str, video_path: Path, duration: float = 0.0) -> Path | None:
        """Generate and cache a 480px JPEG thumbnail for a clip using fast input-seeking."""
        thumb = get_cache_dir() / f"{clip_id}_thumb.jpg"
        if thumb.is_file() and thumb.stat().st_size > 200:
            return thumb
        if not self.ffmpeg or not video_path.is_file():
            return None

        seek = max(0.0, min(duration * 0.2, 5.0)) if duration > 0.5 else 0.0
        tmp_thumb = thumb.with_name(f".tmp_{clip_id}_{uuid.uuid4().hex[:8]}_thumb.jpg")
        cmd = [
            self.ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{seek:.2f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-vf",
            "scale=480:-2",
            "-q:v",
            "5",
            str(tmp_thumb),
        ]
        try:
            subprocess.run(cmd, capture_output=True, timeout=12, creationflags=CREATIONFLAGS)
            if tmp_thumb.is_file() and tmp_thumb.stat().st_size > 200:
                _safe_replace(tmp_thumb, thumb)
                return thumb
        except Exception:
            pass
        finally:
            tmp_thumb.unlink(missing_ok=True)
        return None

    def ensure_filmstrip(self, clip_id: str, video_path: Path, duration: float = 0.0, frames: int = 8) -> Path | None:
        frames = max(2, int(frames))
        """Generate a fast horizontal filmstrip sprite sheet using keyframe-only input seeks.

        Avoids decoding the entire 1440p60 video so the editor video player never competes for CPU/disk.
        Falls back to a single-input tile pass if multi-seek hstack fails.
        """
        strip = get_cache_dir() / f"{clip_id}_strip.jpg"
        if strip.is_file() and strip.stat().st_size > 200:
            return strip
        if not self.ffmpeg or not video_path.is_file():
            return None

        dur = max(duration, 0.5)
        max_ts = max(0.0, dur * 0.94)
        if dur > 0.5:
            max_ts = min(max_ts, max(0.0, dur - 0.25))
        timestamps = [round((i + 0.5) * dur / frames, 2) for i in range(frames)]

        # Build a single FFmpeg command with fast -ss before each -i (jumps straight to keyframes)
        cmd: list[str] = [self.ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-threads", "2"]
        for ts in timestamps:
            clamped_ts = min(ts, max_ts)
            cmd.extend(["-ss", f"{clamped_ts:.2f}", "-noaccurate_seek", "-i", str(video_path)])

        scale_parts = [
            f"[{i}:v]scale=160:90:force_original_aspect_ratio=decrease,pad=160:90:(ow-iw)/2:(oh-ih)/2:black[f{i}]"
            for i in range(frames)
        ]
        hstack_in = "".join(f"[f{i}]" for i in range(frames))
        fc = ";".join(scale_parts) + f";{hstack_in}hstack=inputs={frames}[out]"

        tmp_strip = strip.with_name(f".tmp_{clip_id}_{uuid.uuid4().hex[:8]}_strip.jpg")
        cmd.extend([
            "-filter_complex", fc,
            "-map", "[out]",
            "-frames:v", "1",
            "-q:v", "6",
            str(tmp_strip),
        ])
        try:
            subprocess.run(cmd, capture_output=True, timeout=15, creationflags=CREATIONFLAGS)
            if tmp_strip.is_file() and tmp_strip.stat().st_size > 200:
                _safe_replace(tmp_strip, strip)
                return strip

            # Single-input fallback pass so filmstrips never 404 (spans full duration even for clips >80s)
            tmp_strip.unlink(missing_ok=True)
            fps_rate = frames / max(dur, 0.5)
            vf_fallback = (
                f"fps={fps_rate:.6f},"
                "scale=160:90:force_original_aspect_ratio=decrease,"
                "pad=160:90:(ow-iw)/2:(oh-ih)/2:black,"
                f"tile={frames}x1"
            )
            fb_cmd = [
                self.ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-threads",
                "2",
                "-i",
                str(video_path),
                "-vf",
                vf_fallback,
                "-frames:v",
                "1",
                "-q:v",
                "6",
                str(tmp_strip),
            ]
            subprocess.run(fb_cmd, capture_output=True, timeout=20, creationflags=CREATIONFLAGS)
            if tmp_strip.is_file() and tmp_strip.stat().st_size > 200:
                _safe_replace(tmp_strip, strip)
                return strip
        except Exception:
            pass
        finally:
            tmp_strip.unlink(missing_ok=True)
        return None

    def remux_faststart(self, video_path: Path) -> bool:
        """Remux an MP4 in-place with +faststart (moov atom at front) for instant HTML5 seeking."""
        if not self.ffmpeg or not video_path.is_file():
            return False
        tmp_out = video_path.with_name(f".tmp_fs_{uuid.uuid4().hex[:8]}_{video_path.name}")
        cmd = [
            self.ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video_path),
            "-map",
            "0:v?",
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
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=60, creationflags=CREATIONFLAGS)
            if res.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 1024:
                if (not self.ffprobe) or float(self.probe(tmp_out).get("duration") or 0.0) > 0.0:
                    _safe_replace(tmp_out, video_path)
                    return True
        except Exception:
            pass
        finally:
            tmp_out.unlink(missing_ok=True)
        return False

    def trim_and_export(
        self,
        source_path: Path,
        output_path: Path,
        start: float,
        end: float,
        preset: str = "fast",
        mute: bool = False,
        volume: float = 1.0,
        fade_in: float = 0.0,
        fade_out: float = 0.0,
        encoder: str = "auto",
    ) -> dict[str, Any]:
        """Trim and optionally re-encode/compress a clip."""
        if not self.ffmpeg:
            return {"ok": False, "error": "FFmpeg not found on system."}
        if not source_path.is_file():
            return {"ok": False, "error": "Source clip file not found."}

        start = max(0.0, float(start))
        end = max(start + 0.1, float(end))
        duration = round(end - start, 3)

        # Discord & Web presets always use libx264 High@L4.1 CFR (avoids AMD h264_amf slideshow bug in Discord's player)
        if preset in ("discord_10mb", "discord_25mb", "web_1080p", "web_720p"):
            chosen_enc = "libx264"
        else:
            chosen_enc = self.recommended_encoder if encoder == "auto" else encoder
        audio_modified = mute or abs(volume - 1.0) > 0.01 or fade_in > 0 or fade_out > 0
        use_fast_copy = (preset == "fast") and (not audio_modified)

        output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = output_path.with_name(f".tmp_{uuid.uuid4().hex[:8]}_{output_path.name}")

        if preset == "gif":
            vf = (
                "fps=15,scale=640:-1:flags=lanczos,"
                "split[s0][s1];[s0]palettegen=stats_mode=diff[p];[s1][p]paletteuse=dither=bayer:bayer_scale=3"
            )
            cmd = [
                self.ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{start:.3f}",
                "-t",
                f"{duration:.3f}",
                "-i",
                str(source_path),
                "-vf",
                vf,
                "-loop",
                "0",
                str(tmp_out),
            ]
        elif use_fast_copy:
            cmd = [
                self.ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{start:.3f}",
                "-i",
                str(source_path),
                "-t",
                f"{duration:.3f}",
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-c",
                "copy",
                "-avoid_negative_ts",
                "make_zero",
                "-movflags",
                "+faststart",
                str(tmp_out),
            ]
        else:
            cmd = [
                self.ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{start:.3f}",
                "-i",
                str(source_path),
                "-t",
                f"{duration:.3f}",
            ]

            v_filters: list[str] = []
            v_bitrate_kbps: int | None = None
            a_bitrate_kbps = 128

            src_probe = self.probe(source_path)
            src_w = int(src_probe.get("width") or 1920)
            src_h = int(src_probe.get("height") or 1080)
            src_fps = float(src_probe.get("fps") or 60.0)
            target_fps = 60 if src_fps >= 45 else (30 if src_fps <= 32 else int(round(src_fps)))
            out_w, out_h = src_w, src_h

            def _scaled_dims(max_h: int) -> tuple[int, int]:
                if src_h <= max_h:
                    return max(2, (src_w // 2) * 2), max(2, (src_h // 2) * 2)
                w = max(2, int(round((src_w * (max_h / float(max(src_h, 1)))) / 2.0)) * 2)
                return w, max_h

            has_src_audio = bool(src_probe.get("has_audio"))
            has_out_audio = (not mute) and has_src_audio

            if preset == "discord_10mb":
                total_kbps = int((9.2 * 8000) / max(duration, 0.5))
                a_bitrate_kbps = (96 if total_kbps >= 400 else 64 if total_kbps >= 200 else 48) if has_out_audio else 0
                v_bitrate_kbps = max(80, min(10000, total_kbps - a_bitrate_kbps))
                cap_h = 720 if duration > 25 else 1080
                out_w, out_h = _scaled_dims(cap_h)
                v_filters.append(f"scale=-2:min(trunc(ih/2)*2\\,{cap_h}):flags=lanczos:out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1")
            elif preset == "discord_25mb":
                total_kbps = int((23.5 * 8000) / max(duration, 0.5))
                a_bitrate_kbps = (128 if total_kbps >= 550 else 96 if total_kbps >= 300 else 64) if has_out_audio else 0
                v_bitrate_kbps = max(100, min(14000, total_kbps - a_bitrate_kbps))
                out_w, out_h = _scaled_dims(1080)
                v_filters.append("scale=-2:min(trunc(ih/2)*2\\,1080):flags=lanczos:out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1")
            elif preset == "web_1080p":
                out_w, out_h = _scaled_dims(1080)
                v_filters.append("scale=-2:min(trunc(ih/2)*2\\,1080):flags=lanczos:out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1")
                v_bitrate_kbps = 8000
                a_bitrate_kbps = 160
            elif preset == "web_720p":
                out_w, out_h = _scaled_dims(720)
                v_filters.append("scale=-2:min(trunc(ih/2)*2\\,720):flags=lanczos:out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1")
                v_bitrate_kbps = 4500
                a_bitrate_kbps = 128
            else:
                v_filters.append("scale=trunc(iw/2)*2:trunc(ih/2)*2:out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1")

            cmd.extend(["-map", "0:v:0", "-vf", ",".join(v_filters)])

            # Enforce strict CFR + exact integer-multiple timescale + compliant H.264 level for Discord/Chromium
            timescale = str(max(1000, int(target_fps) * 1000))
            cmd.extend(["-fps_mode", "cfr", "-r", str(target_fps), "-video_track_timescale", timescale])
            cmd.extend(_encoder_args(chosen_enc, v_bitrate_kbps, width=out_w, height=out_h, fps=target_fps))

            if not has_out_audio:
                cmd.append("-an")
            else:
                cmd.extend(["-map", "0:a:0"])
                a_filters: list[str] = ["aresample=async=1:first_pts=0"]
                if abs(volume - 1.0) > 0.01:
                    a_filters.append(f"volume={max(0.0, min(3.0, volume)):.2f}")
                if fade_in > 0:
                    eff_fade_in = min(fade_in, max(0.05, duration - 0.01)) if duration > 0.05 else fade_in
                    a_filters.append(f"afade=t=in:st=0:d={eff_fade_in:.2f}")
                if fade_out > 0 and duration > 0.05:
                    eff_fade_out = min(fade_out, max(0.05, duration - 0.01))
                    fade_st = max(0.0, duration - eff_fade_out)
                    a_filters.append(f"afade=t=out:st={fade_st:.2f}:d={eff_fade_out:.2f}")
                cmd.extend(["-af", ",".join(a_filters)])
                cmd.extend(["-c:a", "aac", "-b:a", f"{a_bitrate_kbps}k", "-ar", "48000", "-ac", "2"])

            cmd.extend(["-avoid_negative_ts", "make_zero", "-movflags", "+faststart", str(tmp_out)])

        try:
            res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600, creationflags=CREATIONFLAGS)
            if res.returncode != 0 or not tmp_out.is_file():
                if not use_fast_copy and preset != "gif" and chosen_enc != "libx264":
                    if tmp_out.exists():
                        tmp_out.unlink(missing_ok=True)
                    return self.trim_and_export(
                        source_path=source_path,
                        output_path=output_path,
                        start=start,
                        end=end,
                        preset=preset,
                        mute=mute,
                        volume=volume,
                        fade_in=fade_in,
                        fade_out=fade_out,
                        encoder="libx264",
                    )
                err = (res.stderr or "FFmpeg export failed").strip()
                tmp_out.unlink(missing_ok=True)
                return {"ok": False, "error": err[-400:]}

            if tmp_out.stat().st_size <= 1024:
                tmp_out.unlink(missing_ok=True)
                return {"ok": False, "error": "Export produced an empty or invalid file (check start/end times)."}
            if preset != "gif" and self.ffprobe:
                out_probe = self.probe(tmp_out)
                if float(out_probe.get("duration") or 0.0) <= 0.0:
                    tmp_out.unlink(missing_ok=True)
                    return {"ok": False, "error": "Export produced a 0-second clip (check start/end times)."}
            _safe_replace(tmp_out, output_path)
            return {"ok": True, "output_path": str(output_path), "size_bytes": output_path.stat().st_size}
        except Exception as exc:
            tmp_out.unlink(missing_ok=True)
            return {"ok": False, "error": str(exc)}

    def merge_clips(self, source_paths: list[Path], output_path: Path) -> dict[str, Any]:
        """Concatenate multiple clips into one MP4 file."""
        if not self.ffmpeg:
            return {"ok": False, "error": "FFmpeg not found on system."}
        if len(source_paths) < 2:
            return {"ok": False, "error": "Select at least 2 clips to merge."}

        output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = output_path.with_name(f".tmp_{uuid.uuid4().hex[:8]}_{output_path.name}")

        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
            for p in source_paths:
                escaped = str(p.resolve()).replace("'", "'\\''")
                tf.write(f"file '{escaped}'\n")
            concat_list = Path(tf.name)

        try:
            probes = [self.probe(p) for p in source_paths]
            all_probed = bool(self.ffprobe) and all(
                pr.get("codec") and int(pr.get("width") or 0) > 0 and int(pr.get("height") or 0) > 0
                for pr in probes
            )
            can_stream_copy = all_probed and len({
                (
                    pr.get("width"),
                    pr.get("height"),
                    pr.get("codec"),
                    pr.get("time_base", ""),
                    pr.get("pix_fmt", ""),
                    round(float(pr.get("fps") or 0.0), 1),
                    pr.get("has_audio"),
                    int(pr.get("audio_streams") or 0),
                    pr.get("audio_codec", ""),
                    int(pr.get("sample_rate") or 0),
                    int(pr.get("channels") or 0),
                )
                for pr in probes
            }) == 1
            copy_ok = False
            if can_stream_copy:
                cmd_copy = [
                    self.ffmpeg,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(concat_list),
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a?",
                    "-c",
                    "copy",
                    "-movflags",
                    "+faststart",
                    str(tmp_out),
                ]
                res = subprocess.run(cmd_copy, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300, creationflags=CREATIONFLAGS)
                copy_ok = res.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 1024

            if not copy_ok:
                tmp_out.unlink(missing_ok=True)
                first_w = next((int(pr["width"]) for pr in probes if int(pr.get("width") or 0) > 0), 1920)
                first_h = next((int(pr["height"]) for pr in probes if int(pr.get("height") or 0) > 0), 1080)
                target_w = max(2, (first_w // 2) * 2)
                target_h = max(2, (first_h // 2) * 2)

                filter_parts: list[str] = []
                concat_inputs: list[str] = []
                for idx, pr in enumerate(probes):
                    filter_parts.append(
                        f"[{idx}:v]scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
                        f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,fps=60,format=yuv420p,setpts=PTS-STARTPTS[v{idx}]"
                    )
                    if pr.get("has_audio"):
                        filter_parts.append(
                            f"[{idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,asetpts=PTS-STARTPTS[a{idx}]"
                        )
                    else:
                        clip_dur = max(0.1, float(pr.get("duration") or 1.0))
                        filter_parts.append(
                            f"anullsrc=r=48000:cl=stereo:d={clip_dur:.3f},asetpts=PTS-STARTPTS[a{idx}]"
                        )
                    concat_inputs.append(f"[v{idx}][a{idx}]")
                filter_parts.append(f"{''.join(concat_inputs)}concat=n={len(source_paths)}:v=1:a=1[vout][aout]")
                fc = ";".join(filter_parts)

                enc_candidates = ["libx264"]

                last_err = "Merge failed"
                merged_ok = False
                for enc in enc_candidates:
                    tmp_out.unlink(missing_ok=True)
                    cmd_reenc: list[str] = [self.ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
                    for p in source_paths:
                        cmd_reenc.extend(["-i", str(p)])
                    cmd_reenc.extend([
                        "-filter_complex", fc,
                        "-map", "[vout]",
                        "-map", "[aout]",
                        "-fps_mode", "cfr",
                        "-r", "60",
                        "-video_track_timescale", "60000",
                        *_encoder_args(enc, 12000, width=target_w, height=target_h, fps=60),
                        "-c:a", "aac",
                        "-b:a", "160k",
                        "-ar", "48000",
                        "-ac", "2",
                        "-movflags", "+faststart+negative_cts_offsets",
                        str(tmp_out),
                    ])
                    res2 = subprocess.run(cmd_reenc, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600, creationflags=CREATIONFLAGS)
                    if res2.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 1024:
                        merged_ok = True
                        break
                    last_err = (res2.stderr or "Merge failed").strip()[-400:]

                if not merged_ok:
                    tmp_out.unlink(missing_ok=True)
                    return {"ok": False, "error": last_err}

            _safe_replace(tmp_out, output_path)
            return {"ok": True, "output_path": str(output_path), "size_bytes": output_path.stat().st_size}
        except Exception as exc:
            tmp_out.unlink(missing_ok=True)
            return {"ok": False, "error": str(exc)}
        finally:
            concat_list.unlink(missing_ok=True)


def _select_h264_level(width: int, height: int, fps: float) -> str:
    """Return the lowest ITU-T H.264 level that legally covers (width, height, fps)."""
    mbs = ((max(width, 16) + 15) // 16) * ((max(height, 16) + 15) // 16)
    mbps = mbs * max(fps, 1.0)
    if mbs <= 8192 and mbps <= 245760:
        return "4.1"  # up to 720p60 / 1080p30
    if mbs <= 8704 and mbps <= 522240:
        return "4.2"  # 1080p60
    if mbs <= 36864 and mbps <= 983040:
        return "5.1"  # 1440p60 / 4K30
    return "5.2"      # 4K60


def _encoder_args(
    encoder: str,
    bitrate_kbps: int | None,
    width: int = 1920,
    height: int = 1080,
    fps: float = 60.0,
) -> list[str]:
    """Build hardware-appropriate, Discord-safe H.264 encoder flags for FFmpeg."""
    if encoder == "h264_amf":
        h264_level = _select_h264_level(width, height, fps)
        args = [
            "-c:v", "h264_amf",
            "-usage", "transcoding",
            "-quality", "balanced",
            "-profile:v", "high",
            "-level:v", h264_level,
            "-bf", "0",
            "-frame_skipping", "0",
            "-enforce_hrd", "0",
            "-filler_data", "0",
            "-preanalysis", "0",
            "-vbaq", "0",
            
            "-g", str(max(30, int(round(fps * 2)))),
            "-pix_fmt", "nv12",
            "-colorspace", "bt709",
            "-color_primaries", "bt709",
            "-color_trc", "bt709",
            "-color_range", "tv",
        ]
        if bitrate_kbps:
            args.extend(["-rc", "vbr_peak", "-b:v", f"{bitrate_kbps}k", "-maxrate", f"{int(bitrate_kbps * 2)}k", "-bufsize", f"{bitrate_kbps * 2}k"])
        else:
            args.extend(["-rc", "cqp", "-qp_i", "20", "-qp_p", "20"])
        return args

    if encoder == "h264_nvenc":
        args = ["-c:v", "h264_nvenc", "-preset", "p4", "-profile:v", "high", "-bf", "0", "-g", "120", "-pix_fmt", "yuv420p"]
        if bitrate_kbps:
            args.extend(["-b:v", f"{bitrate_kbps}k", "-maxrate", f"{int(bitrate_kbps * 1.25)}k", "-bufsize", f"{bitrate_kbps * 2}k"])
        else:
            args.extend(["-cq", "20"])
        return args

    if encoder == "h264_qsv":
        args = ["-c:v", "h264_qsv", "-preset", "medium", "-profile:v", "high", "-bf", "0", "-g", "120", "-pix_fmt", "yuv420p"]
        if bitrate_kbps:
            args.extend(["-b:v", f"{bitrate_kbps}k", "-maxrate", f"{int(bitrate_kbps * 1.25)}k", "-bufsize", f"{bitrate_kbps * 2}k"])
        else:
            args.extend(["-global_quality", "20"])
        return args

    h264_level = _select_h264_level(width, height, fps)
    args = [
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-profile:v", "high",
        "-level:v", h264_level,
        "-bf", "0",
        "-g", "60",
        "-keyint_min", "60",
        "-sc_threshold", "0",
        "-pix_fmt", "yuv420p",
        "-colorspace", "bt709",
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
        "-color_range", "tv",
    ]
    if bitrate_kbps:
        args.extend(["-b:v", f"{bitrate_kbps}k", "-maxrate", f"{int(bitrate_kbps * 1.25)}k", "-bufsize", f"{bitrate_kbps * 2}k"])
    else:
        args.extend(["-crf", "19"])
    return args
