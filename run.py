"""Terminal launcher and test runner for ClipDeck."""

from __future__ import annotations

import argparse
import sys
import time
import unittest
import webbrowser
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend.config import APP_NAME, APP_VERSION  # noqa: E402
from backend.server import ClipDeckApp, start_server  # noqa: E402


def run_tests() -> int:
    loader = unittest.TestLoader()
    suite = loader.discover(str(ROOT_DIR / "tests"), pattern="test_*.py")
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


def main() -> None:
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("ClipDeck.DesktopApp")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description="ClipDeck CLI launcher and test runner")
    parser.add_argument("--test", action="store_true", help="Run automated test suite")
    parser.add_argument("--port", type=int, default=None, help="Override HTTP server port")
    parser.add_argument("--no-browser", action="store_true", help="Do not open browser on startup")
    args = parser.parse_args()

    if args.test:
        sys.exit(run_tests())
    if args.port is not None and not (1 <= args.port <= 65535):
        parser.error("--port must be between 1 and 65535")

    app: ClipDeckApp | None = None
    server = None
    try:
        app = ClipDeckApp()
        server, port = start_server(app, port=args.port)
        url = f"http://127.0.0.1:{port}"

        print(f"{APP_NAME} v{APP_VERSION} running at {url}")
        print(f"Clips folder: {app.config.get('clips_dir')}")
        print(f"FFmpeg: {app.capabilities.get('ffmpeg_path') or 'NOT FOUND'}")
        print(f"Recommended encoder: {app.capabilities.get('recommended_encoder')}")
        print(f"Windows Graphics Capture (gfxcapture): {app.capabilities.get('supports_gfxcapture')}")
        print(f"Desktop Duplication (ddagrab): {app.capabilities.get('supports_ddagrab')}")
        print(f"D3D11 Zero-Copy (d3d11va): {app.capabilities.get('supports_d3d11va')}")
        print(f"Global hotkeys: {app.hotkeys.registration_status}")
        print("Press Ctrl+C to stop.")

        if not args.no_browser:
            webbrowser.open(url)

        while not app.shutdown_requested.is_set():
            app.shutdown_requested.wait(timeout=0.5)
    except KeyboardInterrupt:
        print("\nShutting down ClipDeck...")
    finally:
        if app is not None:
            app.shutdown()
        if server is not None:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
