# Logistics Workbench

A local-first logistics operations workbench that runs in the browser. It can also optionally sync over a local network via a small Python server.

This is a sanitized, public demo: sample names and records are fictional placeholders only. Do not commit real names, credentials, or operational data.

## Quick start (single computer)

Open `index.html` in a browser. No install and no network required. Data stays in that browser. Use Settings to export a JSON backup.

## Optional team sync (same local network)

1. Install Python 3.
2. Run `./start.sh` (macOS/Linux) or `start.bat` (Windows). Default port is 8787.
3. On first start the server writes a token to `config.json`. Share the token only with colleagues on the same LAN.
4. In the workbench, open Settings, choose team sync, and enter the server URL and token.

Do not port-forward or expose this service to the public internet.

See `使用说明.txt` for the Chinese walkthrough.
