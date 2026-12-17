"""Comprehensive unit and integration bug-test suite for ClipDeck.

Run from the ClipDeck root folder:
    python -m unittest discover -s tests -v
or:
    python run.py --test
"""

from __future__ import annotations

import json
import py_compile
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent

from backend.config import ConfigManager, DEFAULT_CONFIG  # noqa: E402
from backend.hotkeys import parse_hotkey  # noqa: E402
from backend.library import _infer_game_from_filename  # noqa: E402
from backend.server import ClipDeckApp, start_server  # noqa: E402
from backend.wasapi import classify_wasapi_for_channels  # noqa: E402


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="ignore")
        return err.code, json.loads(raw) if raw.startswith("{") else {"error": raw}


class TestCoreUnits(unittest.TestCase):
    def test_python_syntax_all_files(self) -> None:
        files = list(ROOT_DIR.rglob("*.py")) + list(ROOT_DIR.rglob("*.pyw"))
        self.assertGreaterEqual(len(files), 8)
        for f in files:
            py_compile.compile(str(f), doraise=True)

    def test_wasapi_3channel_classification(self) -> None:
        mock_wasapi = {
            "render": [
                {"id": "{render-vm}", "name": "VoiceMeeter Input (VB-Audio VoiceMeeter VAIO)", "flow": "render", "is_virtual": True},
                {"id": "{render-vaio3}", "name": "VoiceMeeter VAIO3 Input (VB-Audio VoiceMeeter VAIO3)", "flow": "render", "is_virtual": True},
                {"id": "{render-hifi}", "name": "Hi-Fi Cable Input (VB-Audio Hi-Fi Cable)", "flow": "render", "is_virtual": True},
                {"id": "{render-aux}", "name": "VoiceMeeter Aux Input (VB-Audio VoiceMeeter AUX VAIO)", "flow": "render", "is_virtual": True},
                {"id": "{render-dac}", "name": "Speakers (USB Audio DAC)", "flow": "render", "is_virtual": False},
            ],
            "capture": [
                {"id": "{cap-mic}", "name": "Microphone (USB Condenser Mic)", "flow": "capture", "is_virtual": False},
                {"id": "{cap-cam}", "name": "Microphone (Onn 1440p Webcam)", "flow": "capture", "is_virtual": False},
                {"id": "{cap-vm}", "name": "VoiceMeeter Out B1 (VB-Audio VoiceMeeter VAIO)", "flow": "capture", "is_virtual": True},
            ],
        }
        groups = classify_wasapi_for_channels(mock_wasapi)
        self.assertEqual(len(groups["game"]), 5)
        self.assertEqual(len(groups["chat"]), 5)
        # Physical mics only (virtual cable output filtered out by default)
        self.assertEqual(len(groups["mic"]), 2)
        self.assertTrue(all(not d["is_virtual"] for d in groups["mic"]))
        self.assertEqual(set(d["id"] for d in groups["game"]) & set(d["id"] for d in groups["mic"]), set())

    def test_hotkey_parser(self) -> None:
        self.assertIsNotNone(parse_hotkey("Alt+F10"))
        self.assertIsNotNone(parse_hotkey("Ctrl+Shift+S"))
        self.assertIsNone(parse_hotkey(""))
        self.assertIsNone(parse_hotkey("Alt+INVALIDKEY"))

    def test_game_name_inference(self) -> None:
        self.assertEqual(_infer_game_from_filename("War_Thunder_2026-12-12_22-30-00"), "War Thunder")
        self.assertEqual(_infer_game_from_filename("REC_Arma_Reforger_2026-12-12_23-00-00"), "Arma Reforger")
        self.assertEqual(_infer_game_from_filename("2026-12-12_clip"), "Desktop")

    def test_config_persistence_and_3ch_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_file = Path(td) / "config.json"
            clips_dir = Path(td) / "my_clips"
            cm = ConfigManager(config_path=cfg_file)
            cm.update({
                "clips_dir": str(clips_dir),
                "replay_seconds": 120,
                "game_audio_device": "{render-vm}",
                "chat_audio_device": "{render-vaio3}",
                "mic_audio_device": "{cap-mic}",
                "chat_audio_volume": 1.25,
            })
            cm2 = ConfigManager(config_path=cfg_file)
            self.assertEqual(cm2.get("game_audio_device"), "{render-vm}")
            self.assertEqual(cm2.get("chat_audio_device"), "{render-vaio3}")
            self.assertEqual(cm2.get("mic_audio_device"), "{cap-mic}")
            self.assertAlmostEqual(cm2.get("chat_audio_volume"), 1.25)
            self.assertIn("low_priority_capture", DEFAULT_CONFIG)


class TestEndToEndServerAndMedia(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._td = tempfile.TemporaryDirectory(prefix="clipdeck_e2e_")
        cls.td_path = Path(cls._td.name)
        cls.clips_dir = cls.td_path / "clips"
        cls.clips_dir.mkdir()
        cls.cfg_path = cls.td_path / "config.json"
        cls.db_path = cls.td_path / "library.db"
        cls.cfg_path.write_text(
            json.dumps({
                "clips_dir": str(cls.clips_dir),
                "segment_seconds": 2,
                "replay_seconds": 15,
                "fps": 30,
            }),
            encoding="utf-8",
        )

        cls.sample_mp4 = cls.clips_dir / "War_Thunder_2026-12-12_22-30-00.mp4"
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=4",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                str(cls.sample_mp4),
            ],
            check=True,
        )

        cls.app = ClipDeckApp(config_path=cls.cfg_path, db_path=cls.db_path)
        cls.server, cls.port = start_server(cls.app, port=0)
        cls.base_url = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.app.shutdown()
        cls.server.shutdown()
        cls._td.cleanup()

    def test_01_ui_and_status_and_diagnostics(self) -> None:
        with urllib.request.urlopen(f"{self.base_url}/", timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            html = resp.read().decode("utf-8")
            self.assertIn("Discord / Chat Audio", html)

        st, data = _http_json(f"{self.base_url}/api/status")
        self.assertEqual(st, 200)
        self.assertTrue(data["capabilities"]["available"])

        st, settings = _http_json(f"{self.base_url}/api/settings")
        self.assertEqual(st, 200)
        self.assertIn("game_audio_devices", settings)
        self.assertIn("chat_audio_devices", settings)
        self.assertIn("mic_audio_devices", settings)

        st, diag = _http_json(f"{self.base_url}/api/diagnostics")
        self.assertEqual(st, 200)
        self.assertTrue(diag["ok"])

    def test_02_3channel_ffmpeg_filtergraph_builder(self) -> None:
        mock_audio_inputs = [
            {"kind": "pipe", "pipe_name": r"\\.\pipe\game", "fmt": "f32le", "rate": 48000, "channels": 2, "volume": 1.0},
            {"kind": "pipe", "pipe_name": r"\\.\pipe\chat", "fmt": "f32le", "rate": 48000, "channels": 2, "volume": 1.2},
            {"kind": "pipe", "pipe_name": r"\\.\pipe\mic", "fmt": "f32le", "rate": 48000, "channels": 1, "volume": 0.9},
        ]
        cmd, _, _ = self.app.recorder._build_capture_cmd(["out.mp4"], mock_audio_inputs, allow_zero_copy=False)
        self.assertEqual(cmd.count("-filter_complex"), 1)
        fc = cmd[cmd.index("-filter_complex") + 1]
        self.assertIn("amix=inputs=3:duration=longest:dropout_transition=0:normalize=0[aout]", fc)
        self.assertIn("volume=1.20", fc)
        self.assertIn("volume=0.90", fc)

    def test_03_library_streaming_thumbs_and_metadata(self) -> None:
        st, lib = _http_json(f"{self.base_url}/api/library")
        self.assertEqual(st, 200)
        self.assertGreaterEqual(len(lib["clips"]), 1)
        clip = next(c for c in lib["clips"] if c["filename"] == self.sample_mp4.name)
        cid = clip["id"]

        req = urllib.request.Request(f"{self.base_url}/api/clips/{cid}/stream", headers={"Range": "bytes=0-1023"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.status, 206)
            self.assertEqual(len(resp.read()), 1024)

        with urllib.request.urlopen(f"{self.base_url}/api/clips/{cid}/thumbnail", timeout=15) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read()[:2], b"\xff\xd8")
        with urllib.request.urlopen(f"{self.base_url}/api/clips/{cid}/filmstrip", timeout=20) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read()[:2], b"\xff\xd8")

        st, patched = _http_json(
            f"{self.base_url}/api/clips/{cid}",
            method="PATCH",
            payload={"title": "Clean Air Kill", "favorite": True, "tags": "clutch, air"},
        )
        self.assertEqual(st, 200)
        self.assertTrue(patched["clip"]["favorite"])

    def test_04_trim_presets_gif_merge_and_delete(self) -> None:
        _, lib = _http_json(f"{self.base_url}/api/library")
        clip = next(c for c in lib["clips"] if c["filename"] == self.sample_mp4.name)
        cid = clip["id"]

        st, t1 = _http_json(
            f"{self.base_url}/api/clips/{cid}/trim",
            method="POST",
            payload={"start": 0.5, "end": 2.5, "preset": "fast", "title": "Fast Trim"},
        )
        self.assertEqual(st, 200)
        self.assertTrue(t1["ok"])
        t1_id = t1["clip"]["id"]

        st, t2 = _http_json(
            f"{self.base_url}/api/clips/{cid}/trim",
            method="POST",
            payload={"start": 1.0, "end": 3.0, "preset": "discord_10mb", "volume": 1.2, "fade_in": 0.2, "fade_out": 0.2},
        )
        self.assertEqual(st, 200)
        self.assertTrue(t2["ok"])
        self.assertLess(t2["clip"]["size_bytes"], 10 * 1024 * 1024)

        st, gif = _http_json(
            f"{self.base_url}/api/clips/{cid}/trim",
            method="POST",
            payload={"start": 0.5, "end": 1.5, "preset": "gif"},
        )
        self.assertEqual(st, 200)
        self.assertTrue(gif["ok"] and gif["is_gif"])

        st, merged = _http_json(
            f"{self.base_url}/api/clips/merge",
            method="POST",
            payload={"clip_ids": [cid, t1_id], "title": "Highlight Reel"},
        )
        self.assertEqual(st, 200)
        self.assertTrue(merged["ok"])

        st, deleted = _http_json(f"{self.base_url}/api/clips/{t1_id}", method="DELETE")
        self.assertEqual(st, 200)
        self.assertTrue(deleted["ok"])

    def test_05_instant_replay_buffer_and_error_handling(self) -> None:
        st, err = _http_json(f"{self.base_url}/api/recorder/save-replay", method="POST")
        self.assertEqual(st, 200)
        self.assertFalse(err["ok"])

        st, started = _http_json(f"{self.base_url}/api/recorder/buffer/start", method="POST")
        self.assertEqual(st, 200)
        self.assertTrue(started["ok"])
        time.sleep(3.2)
        st, saved = _http_json(f"{self.base_url}/api/recorder/save-replay", method="POST")
        self.assertEqual(st, 200)
        self.assertTrue(saved["ok"])
        self.assertGreater(saved["clip"]["size_bytes"], 1024)
        # Ensure replay clip is strictly bounded near configured replay_seconds (15s), not an unbounded recording
        self.assertLessEqual(saved["clip"]["duration"], 17.5)
        st, stopped = _http_json(f"{self.base_url}/api/recorder/buffer/stop", method="POST")
        self.assertEqual(st, 200)
        self.assertTrue(stopped["ok"])

        st, not_found = _http_json(f"{self.base_url}/api/clips/0000000000000000")
        self.assertEqual(st, 404)
        self.assertIn("error", not_found)


if __name__ == "__main__":
    unittest.main(verbosity=2)
