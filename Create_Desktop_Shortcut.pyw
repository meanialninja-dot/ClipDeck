"""Double-click launcher to create the ClipDeck Desktop shortcut on Windows."""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.server import ClipDeckApp


def _show_message(title: str, body: str, is_error: bool = False) -> None:
    if sys.platform == "win32":
        flags = 0x10 if is_error else 0x40  # MB_ICONERROR / MB_ICONINFORMATION
        try:
            ctypes.windll.user32.MessageBoxW(None, body, title, flags)
            return
        except Exception:
            pass
    print(f"{title}: {body}")


def main() -> None:
    res = ClipDeckApp.create_desktop_shortcut()

    if res.get("ok"):
        path = res.get("path", "your Desktop")
        sm_path = res.get("start_menu_path", "")
        details = f"Desktop: {path}\nStart Menu: {sm_path}" if sm_path else path
        _show_message(
            "ClipDeck Shortcuts Created",
            f"ClipDeck Desktop & Start Menu shortcuts created successfully!\n\n{details}",
            is_error=False,
        )
    else:
        err = res.get("error", "Unknown error creating desktop shortcut.")
        _show_message(
            "ClipDeck Shortcut Error",
            f"Could not create desktop shortcut:\n\n{err}",
            is_error=True,
        )


if __name__ == "__main__":
    main()
