"""ClipDeck desktop launcher (no console window on Windows).

Double-click this file on Windows 11 to launch ClipDeck as a standalone desktop window.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import shutil
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend.config import APP_NAME, get_app_data_dir  # noqa: E402
from backend.server import ClipDeckApp, start_server  # noqa: E402

DEFAULT_PORT = 18420
DEFAULT_URL = f"http://127.0.0.1:{DEFAULT_PORT}"


def _get_configured_port() -> int:
    """Read configured port from %LOCALAPPDATA%\\ClipDeck\\config.json (falling back to 18420)."""
    try:
        if platform.system() == "Windows":
            base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
            cfg_path = base / APP_NAME / "config.json"
        else:
            cfg_path = get_app_data_dir() / "config.json"
        if cfg_path.is_file():
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and "port" in raw:
                port = int(raw["port"])
                if 1 <= port <= 65535:
                    return port
    except Exception:
        pass
    return DEFAULT_PORT


def _probe_existing_instance(base_url: str = DEFAULT_URL, timeout: float = 0.6) -> bool:
    """Check whether a ClipDeck server is already running at base_url."""
    try:
        with urllib.request.urlopen(f"{base_url}/api/status", timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return False
            data = json.loads(resp.read().decode("utf-8"))
            return isinstance(data, dict) and data.get("app") == "ClipDeck"
    except Exception:
        return False


def _find_chromium_app_browser() -> str | None:
    """Locate Brave, Edge, or Chrome on Windows to launch in standalone --app desktop window mode."""
    if platform.system() != "Windows":
        for name in ("brave-browser", "microsoft-edge", "google-chrome", "chromium"):
            found = shutil.which(name)
            if found:
                return found
        return None

    pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")

    candidates = [
        Path(pf) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
        Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    if local:
        candidates.insert(1, Path(local) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe")
        candidates.append(Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe")
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def _launch_chromium_app(browser: str, url: str) -> subprocess.Popen:
    profile_dir = get_app_data_dir() / "app_window_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    return subprocess.Popen(
        [
            browser,
            f"--app={url}",
            f"--user-data-dir={profile_dir}",
            "--window-size=1380,860",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-mode",
        ]
    )


def _open_existing_window(url: str) -> None:
    browser = _find_chromium_app_browser()
    if browser:
        try:
            _launch_chromium_app(browser, url)
            return
        except Exception:
            pass
    webbrowser.open(url)


def _wait_until_shutdown(app: ClipDeckApp) -> None:
    while not app.shutdown_requested.is_set():
        app.shutdown_requested.wait(timeout=0.5)


def _get_kernel32():
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    return k32


def _runtime_port_file() -> Path:
    return get_app_data_dir() / "runtime_port.json"


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            k32 = _get_kernel32()
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h:
                return ctypes.get_last_error() == 5
            k32.CloseHandle(h)
            return True
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except Exception:
        return True


def _read_runtime_port(fallback: int) -> int:
    try:
        data = json.loads(_runtime_port_file().read_text(encoding="utf-8"))
        pid = int(data.get("pid", 0) or 0)
        if pid > 0 and not _is_pid_alive(pid):
            return fallback
        p = int(data.get("port", fallback))
        if 1 <= p <= 65535:
            return p
    except Exception:
        pass
    return fallback


def _write_runtime_port(port: int) -> None:
    p = _runtime_port_file()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        return
    tmp = p.with_name(f"{p.stem}.{os.getpid()}.tmp")
    payload = json.dumps({"port": int(port), "pid": os.getpid()})
    for attempt in range(5):
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, p)
            return
        except PermissionError:
            time.sleep(0.05 * (attempt + 1))
        except Exception:
            break
    try:
        tmp.unlink(missing_ok=True)
    except Exception:
        pass


def _acquire_single_instance_mutex() -> int | None:
    if sys.platform != "win32":
        return None
    try:
        k32 = _get_kernel32()
        handle = k32.CreateMutexW(None, False, "Local\\ClipDeckSingleInstanceMutex")
        if not handle:
            return None
        if ctypes.get_last_error() == 183:
            k32.CloseHandle(handle)
            return -1
        return int(handle)
    except Exception:
        return None


def _set_windows_app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("ClipDeck.DesktopApp")
    except Exception:
        pass


def _find_clipdeck_window_hwnd(browser_pid: int | None, timeout: float = 6.0) -> int | None:
    """Locate the visible ClipDeck Chromium --app HWND on Windows."""
    if sys.platform != "win32":
        return None
    try:
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found: list[int] = []

            def _cb(hwnd: int, _lp: int) -> bool:
                if not user32.IsWindowVisible(hwnd):
                    return True
                cls_buf = ctypes.create_unicode_buffer(128)
                user32.GetClassNameW(hwnd, cls_buf, 128)
                if cls_buf.value != "Chrome_WidgetWin_1":
                    return True
                title_buf = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, title_buf, 256)
                title = title_buf.value
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if (browser_pid and pid.value == browser_pid) or "ClipDeck" in title:
                    found.append(int(hwnd))
                    return False
                return True

            user32.EnumWindows(WNDENUMPROC(_cb), 0)
            if found:
                return found[0]
            time.sleep(0.15)
    except Exception:
        pass
    return None


def _stamp_window_taskbar_identity(hwnd: int) -> None:
    """Stamp ClipDeck AppUserModelID, relaunch metadata, and .ico icon onto the browser app HWND."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        icon_path = ROOT_DIR / "assets" / "ClipDeck.ico"
        if icon_path.is_file():
            IMAGE_ICON = 1
            LR_LOADFROMFILE = 0x0010
            WM_SETICON = 0x0080
            hicon_small = user32.LoadImageW(None, str(icon_path), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
            hicon_big = user32.LoadImageW(None, str(icon_path), IMAGE_ICON, 32, 32, LR_LOADFROMFILE)
            if hicon_small:
                user32.SendMessageW(wintypes.HWND(hwnd), WM_SETICON, 0, hicon_small)
            if hicon_big:
                user32.SendMessageW(wintypes.HWND(hwnd), WM_SETICON, 1, hicon_big)

        # Stamp PKEY_AppUserModel_ID / RelaunchCommand / DisplayName / IconResource via SHGetPropertyStoreForWindow
        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class PROPERTYKEY(ctypes.Structure):
            _fields_ = [("fmtid", GUID), ("pid", wintypes.DWORD)]

        class PROPVARIANT(ctypes.Structure):
            _fields_ = [
                ("vt", wintypes.USHORT),
                ("wReserved1", wintypes.WORD),
                ("wReserved2", wintypes.WORD),
                ("wReserved3", wintypes.WORD),
                ("pwszVal", ctypes.c_void_p),
                ("pad", ctypes.c_void_p),
            ]

        IID_IPropertyStore = GUID(0x886D8EEB, 0x8CF2, 0x4446, (ctypes.c_ubyte * 8)(0x8D, 0x02, 0xCD, 0xBA, 0x1D, 0xBD, 0xCF, 0x99))
        FMTID_AUMID = GUID(0x9F4C2855, 0x9F79, 0x4B39, (ctypes.c_ubyte * 8)(0xA8, 0xD0, 0xE1, 0xD4, 0x2D, 0xE1, 0xD5, 0xF3))

        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.SHGetPropertyStoreForWindow.argtypes = [wintypes.HWND, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
        shell32.SHGetPropertyStoreForWindow.restype = ctypes.c_long

        p_store = ctypes.c_void_p()
        hr = shell32.SHGetPropertyStoreForWindow(wintypes.HWND(hwnd), ctypes.byref(IID_IPropertyStore), ctypes.byref(p_store))
        if hr == 0 and p_store.value:
            vtbl = ctypes.cast(ctypes.cast(p_store, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
            SetValue = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT))(vtbl[6])
            Commit = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtbl[7])
            Release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])

            def _set_str(pid: int, val: str) -> None:
                pk = PROPERTYKEY(FMTID_AUMID, pid)
                buf = (val + "\x00").encode("utf-16-le")
                mem = ole32.CoTaskMemAlloc(len(buf))
                if not mem:
                    return
                ctypes.memmove(mem, buf, len(buf))
                pv = PROPVARIANT(31, 0, 0, 0, mem, None)
                try:
                    SetValue(p_store, ctypes.byref(pk), ctypes.byref(pv))
                finally:
                    ole32.CoTaskMemFree(mem)

            pyw_exe = str(Path(sys.executable).parent / "pythonw.exe")
            if not Path(pyw_exe).is_file():
                pyw_exe = sys.executable
            relaunch_cmd = f'"{pyw_exe}" "{ROOT_DIR / "ClipDeck.pyw"}"'
            _set_str(5, "ClipDeck.DesktopApp")
            _set_str(2, relaunch_cmd)
            _set_str(4, "ClipDeck")
            if icon_path.is_file():
                _set_str(3, f"{icon_path},0")
            Commit(p_store)
            Release(p_store)
    except Exception:
        pass


def _close_browser_gracefully(proc: subprocess.Popen, hwnd: int | None) -> None:
    if sys.platform == "win32" and hwnd:
        try:
            from ctypes import wintypes
            WM_CLOSE = 0x0010
            ctypes.WinDLL("user32", use_last_error=True).PostMessageW(wintypes.HWND(hwnd), WM_CLOSE, 0, 0)
            proc.wait(timeout=3.0)
            return
        except Exception:
            pass
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            pass


def main() -> None:
    _set_windows_app_id()
    background_mode = "--background" in sys.argv[1:]
    # Single-instance guard: acquire Windows mutex first to prevent rapid double-click races.
    configured_port = _get_configured_port()
    mutex_handle = _acquire_single_instance_mutex()
    if mutex_handle == -1:
        found_url: str | None = None
        for _ in range(12):
            rt_port = _read_runtime_port(configured_port)
            for cand_port in (rt_port, configured_port):
                cand_url = f"http://127.0.0.1:{cand_port}"
                if _probe_existing_instance(cand_url, timeout=0.4):
                    found_url = cand_url
                    break
            if found_url:
                break
            time.sleep(0.35)
        if found_url and not background_mode:
            _open_existing_window(found_url)
        return

    app: ClipDeckApp | None = None
    server = None
    wrote_port_file = False
    try:
        rt_port = _read_runtime_port(configured_port)
        for cand_port in (rt_port, configured_port):
            cand_url = f"http://127.0.0.1:{cand_port}"
            if _probe_existing_instance(cand_url, timeout=0.6):
                if not background_mode:
                    _open_existing_window(cand_url)
                return

        app = ClipDeckApp()
        server, port = start_server(app)
        _write_runtime_port(port)
        wrote_port_file = True
        url = f"http://127.0.0.1:{port}"

        if background_mode:
            _wait_until_shutdown(app)
            return

        # 1. Prefer native pywebview window if user has pywebview installed
        try:
            import webview  # type: ignore

            webview.create_window(APP_NAME, url, width=1380, height=860, min_size=(960, 640))
            webview.start()
            return
        except Exception:
            pass

        # 2. Launch Brave / Edge / Chrome in standalone desktop app window mode
        browser = _find_chromium_app_browser()
        if browser:
            try:
                t0 = time.monotonic()
                proc = _launch_chromium_app(browser, url)
                hwnd = _find_clipdeck_window_hwnd(proc.pid, timeout=6.0) if sys.platform == "win32" else None
                if hwnd:
                    _stamp_window_taskbar_identity(hwnd)
                    user32 = ctypes.WinDLL("user32", use_last_error=True)
                    while user32.IsWindow(hwnd):
                        if app.shutdown_requested.is_set():
                            break
                        app.shutdown_requested.wait(timeout=0.25)
                    if app.shutdown_requested.is_set():
                        _close_browser_gracefully(proc, hwnd)
                    return

                while proc.poll() is None:
                    if app.shutdown_requested.is_set():
                        break
                    app.shutdown_requested.wait(timeout=0.25)

                if app.shutdown_requested.is_set():
                    _close_browser_gracefully(proc, hwnd)
                    return

                elapsed = time.monotonic() - t0
                # Treat a quick clean exit (< 2.5s) as a Brave/Chromium background handoff;
                # otherwise exit cleanly when the user closes the window.
                if elapsed < 2.5 and proc.returncode == 0:
                    _wait_until_shutdown(app)
                return
            except OSError:
                pass

        # 3. Fallback: open default browser and keep server alive until shutdown or Ctrl+C
        webbrowser.open(url)
        _wait_until_shutdown(app)
    except KeyboardInterrupt:
        pass
    finally:
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
        if wrote_port_file:
            try:
                _runtime_port_file().unlink(missing_ok=True)
            except Exception:
                pass
        if app is not None:
            try:
                app.shutdown()
            except Exception:
                pass
        if mutex_handle and mutex_handle != -1 and sys.platform == "win32":
            try:
                from ctypes import wintypes
                _get_kernel32().CloseHandle(wintypes.HANDLE(mutex_handle))
            except Exception:
                pass


if __name__ == "__main__":
    main()
