# Security Policy

## Architecture & Privacy Commitments

ClipDeck is designed as a **100% local desktop application** with zero cloud accounts, zero telemetry, and zero external network calls:

- **Loopback-only HTTP server**: The local UI server binds exclusively to `127.0.0.1` (default port `18420`).
- **Anti-DNS-rebinding & Anti-CSRF**: Every request is validated against loopback `Host` headers (`127.0.0.1` / `localhost`), and mutating API endpoints (`POST`, `PATCH`, `DELETE`, `OPTIONS`) reject cross-origin `Origin` headers with `403 Forbidden`. Wildcard CORS (`*`) is never used.
- **Defensive HTTP headers**: Responses include `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and a strict `Content-Security-Policy` on HTML pages.
- **Local-only file handling**: Library imports reject UNC network paths (`\\server\share`) to prevent accidental SMB/NTLM credential leakage on Windows. All subprocess calls use explicit argument lists with `shell=False`.
- **Safe opt-in defaults**: Instant Replay auto-start is disabled by default (`auto_start_buffer: false`), audio channels start unassigned until you select them, and no background recording starts without your explicit action.
- **Zero unsigned executables**: ClipDeck runs directly from readable Python standard-library source (`.pyw`) and local HTML/CSS/JS with no unsigned `.exe` or `.bat` launchers, keeping it compatible with Windows 11 Smart App Control.

## Supported Versions

| Version | Supported |
| ------- | --------- |
| 2.2.x   | Yes       |
| < 2.2   | No        |

## Reporting a Vulnerability

If you discover a security issue in ClipDeck, please **do not** open a public issue with exploit details. Instead:

1. Use GitHub's private **Security Advisories** ("Report a vulnerability") feature on the repository if enabled, or contact the repository maintainer privately.
2. Include the ClipDeck version, your Windows/Python/FFmpeg version, reproduction steps, and the observed impact.

Confirmed security fixes will be released promptly and documented in the changelog.
