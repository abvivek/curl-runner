# cURL Runner & Pretty Response Viewer

A lightweight local web UI and Python proxy for pasting `curl` commands, executing them, and inspecting formatted responses.

## Files

- `index.html` — Standalone, zero-dependency HTML/CSS/JS interface. Works directly in the browser (`Browser fetch` mode for CORS-enabled endpoints) or via the local proxy (`Local proxy (/run)`).
- `app.py` — Local Python HTTP server (`http://127.0.0.1:8787`) that serves `index.html` (with an embedded fallback copy) and runs `curl.exe` via `POST /run` to bypass browser CORS restrictions and capture full HTTP status codes and response headers.

## Features

- **cURL Parser**: Supports bash and Windows `cmd` line continuations (`\` and `^`), single/double/`$'...'` quotes, `-X`/`--request`, `-H`/`--header`, `-d`/`--data`/`--data-raw`/`--data-binary`/`--data-urlencode`, `-F`/`--form`, `-G`/`--get`, `-u`/`--user` (Basic Auth), `-A`, `-e`, `-b`, and common transport flags (`-L`, `-s`, `-k`, `--compressed`, `-i`, etc.).
- **Pretty Response Formatting**:
  - **JSON**: Interactive collapsible tree view (`Tree View` toggle with `Expand All` / `Collapse All`) and syntax-highlighted formatted output, plus NDJSON support.
  - **HTML / XML / SVG**: Indented and syntax-highlighted markup, plus a sandboxed **HTML Preview** tab for HTML responses.
  - **Included Headers**: Automatically strips leading HTTP header blocks (e.g. from `curl -i` / `--include`) in the **Pretty** view while keeping the untouched output in **Raw**.
- **Inspection & Utilities**: Status badge, response time (`ms`), payload size, `Headers & Request` table, live search/highlight, line-wrap toggle, `Copy`, `Download`, sample requests, and `localStorage` command history.

## Usage

### Option 1: Run with the local Python server (recommended, avoids CORS)

Requires Python 3 and `curl.exe` (included on Windows 10/11).

```powershell
python app.py
```

This starts the server at `http://127.0.0.1:8787`, opens it in your default browser, and selects **Local proxy (`/run`)** automatically.

### Option 2: Open `index.html` directly

Open `index.html` in any modern browser. Use **Browser fetch** for APIs that allow CORS, or switch **Runner** to **Local proxy (`/run`)** while `python app.py` is running.
