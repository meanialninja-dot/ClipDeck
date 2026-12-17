# ClipDeck v2.2.0

Lightweight, local-first **Instant Replay & Clip Studio** for Windows 11. Built with pure Python (standard library only), local HTML/CSS/JS, FFmpeg, and native Windows WASAPI 3-channel audio capture.

Zero cloud accounts. Zero telemetry. Zero unsigned `.exe` launchers.

## Highlights

- **Instant Replay Ring Buffer**: Continuously buffers the last 15s to 300s (default 60s) and saves the exact tail window on demand with a global hotkey (`Alt+F10`).
- **Manual Full-Length Recording**: Toggle start/stop recording anytime (`Alt+F9`) with crash-safe fragmented MP4 writing.
- **Hardware GPU Encoding**: Auto-detects AMD AMF (`h264_amf`), NVIDIA NVENC (`h264_nvenc`), Intel QSV (`h264_qsv`), or falls back to `libx264`.
- **3-Channel WASAPI Audio**: Independently route and mix **Game Audio** (loopback), **Chat / Discord Audio** (loopback), and **Microphone** (capture) with optional mic voice boost and game auto-ducking.
- **Built-in Clip Library & Trimmer**: Browse by game, search, favorite, frame-step trim, adjust volume/fades, merge highlight reels, and export directly to Discord 10 MB, Discord 25 MB, 1080p/720p web MP4, or GIF.
- **Standalone Desktop Window**: Launches cleanly via `ClipDeck.pyw` into a frameless Brave, Edge, or Chrome app window with its own Windows taskbar icon and AppUserModelID.

## Requirements

- **Windows 11** (or Windows 10)
- **Python 3.10+** (standard library only, no `pip install` required)
- **FFmpeg** on `PATH` (run `install_ffmpeg.ps1` to install `Gyan.FFmpeg` via WinGet)

## Quick Start

1. Install FFmpeg (if not already installed):
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install_ffmpeg.ps1
   ```
2. Double-click **`ClipDeck.pyw`** (or run `pythonw ClipDeck.pyw`).
3. Open **Settings** inside ClipDeck to choose your **Game**, **Chat**, and **Microphone** audio devices (or click **Auto-Match**), set your preferred resolution/FPS/hotkeys, and click **Save Settings**.
4. Optional: Click **Create Desktop Shortcut** in Settings (or run `Create_Desktop_Shortcut.pyw`) to add a ClipDeck shortcut to your Desktop and Start Menu.

## Default Settings

ClipDeck ships with safe, hardware-agnostic defaults that every user can customize in **Settings** (saved locally to `%LOCALAPPDATA%\ClipDeck\config.json`):

| Setting | Default | Notes |
| --- | --- | --- |
| Clips Folder | `~/Videos/ClipDeck` | Auto-created per user; change to any local drive/folder |
| Replay Buffer Length | `60s` | Adjustable from 15s to 300s |
| FPS / Resolution | `60 FPS` / `Native` | Supports Native, 1080p, or 720p |
| Video / Audio Bitrate | `16000 kbps` / `192 kbps` | Tunable in Settings |
| Encoder / Capture Backend | `Auto` / `Auto` | Auto-selects GPU hardware encoder and Windows Graphics Capture |
| Audio Devices (Game / Chat / Mic) | `Unassigned` | Select your own devices or use Auto-Match in Settings |
| Mic Voice Boost | `On` | High-pass + gentle compression for clear voice comms |
| Auto-Duck Game on Mic | `Off` | Opt-in sidechain ducking when speaking |
| Auto-Start Replay Buffer | `Off` | Opt-in so nothing records until you start it |
| Save Replay / Toggle Record Hotkeys | `Alt+F10` / `Alt+F9` | Click-to-bind hotkey recorder in Settings |
| Default Export Preset | `Discord 10 MB` | Also supports Discord 25 MB, 1080p, 720p, Fast Copy, and GIF |
| Local Server Port | `18420` | Bound strictly to `127.0.0.1` |

## Security & Privacy

See [SECURITY.md](SECURITY.md) for the full threat model and security controls, including loopback-only binding, anti-DNS-rebinding `Host` checks, anti-CSRF `Origin` enforcement, strict CSP headers, and UNC path blocking.

## Running Tests

```bash
python run.py --test
python tests/playtest_bot.py
```

## License

MIT License. See [LICENSE](LICENSE).
