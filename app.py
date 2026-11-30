"""Local page: paste a curl command, run it, view the response."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def parse_shell_words(command: str) -> list[str]:
    """Split a bash-style or cmd-style curl command into argv.

    Windows cmd does not treat single quotes or trailing backslashes as bash does.
    """
    text = command.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("^\n", " ").replace("\\\n", " ")
    words: list[str] = []
    buf: list[str] = []
    has_token = False
    i = 0
    n = len(text)
    quote: str | None = None
    while i < n:
        c = text[i]
        if quote == "$'":
            if c == "\\" and i + 1 < n:
                nxt = text[i + 1]
                esc_map = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", "'": "'", '"': '"'}
                if nxt in esc_map:
                    buf.append(esc_map[nxt])
                    i += 2
                    continue
                if nxt == "x" and i + 3 < n:
                    hex_part = text[i + 2 : i + 4]
                    if all(ch in "0123456789abcdefABCDEF" for ch in hex_part):
                        buf.append(chr(int(hex_part, 16)))
                        i += 4
                        continue
                buf.append(nxt)
                i += 2
                continue
            if c == "'":
                quote = None
            else:
                buf.append(c)
            i += 1
            continue
        if quote == "'":
            if c == "'":
                quote = None
            else:
                buf.append(c)
            i += 1
            continue
        if quote == '"':
            if c == "\\" and i + 1 < n and text[i + 1] in '"\\$`':
                buf.append(text[i + 1])
                i += 2
                continue
            if c == "^" and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                quote = None
            else:
                buf.append(c)
            i += 1
            continue
        if c in " \t\n":
            if has_token:
                words.append("".join(buf))
                buf = []
                has_token = False
            i += 1
            continue
        if c == "$" and i + 1 < n and text[i + 1] == "'":
            has_token = True
            quote = "$'"
            i += 2
            continue
        if c in ("\\", "^") and i + 1 < n:
            has_token = True
            buf.append(text[i + 1])
            i += 2
            continue
        if c in "'\"":
            has_token = True
            quote = c
            i += 1
            continue
        has_token = True
        buf.append(c)
        i += 1
    if quote:
        raise ValueError("Unclosed quote in the curl command.")
    if has_token:
        words.append("".join(buf))
    return words


def parse_dumped_headers(raw: str) -> tuple[int | None, str, dict[str, str], str]:
    """Extract the final HTTP status line and headers from curl --dump-header output."""
    text = raw.replace("\r\n", "\n").strip()
    if not text:
        return None, "", {}, ""
    blocks = [b for b in text.split("\n\n") if b.strip()]
    last_block = blocks[-1] if blocks else ""
    lines = [ln for ln in last_block.split("\n") if ln.strip()]
    status: int | None = None
    status_text = ""
    headers: dict[str, str] = {}
    content_type = ""
    for idx, line in enumerate(lines):
        if idx == 0 and line.upper().startswith("HTTP/"):
            parts = line.split(" ", 2)
            if len(parts) >= 2 and parts[1].isdigit():
                status = int(parts[1])
                status_text = parts[2].strip() if len(parts) >= 3 else ""
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            key = k.strip()
            val = v.strip()
            if key:
                if key in headers:
                    headers[key] = f"{headers[key]}, {val}"
                else:
                    headers[key] = val
                if key.lower() == "content-type":
                    content_type = val
    return status, status_text, headers, content_type

HOST = "127.0.0.1"
PORT = 8787
MAX_BODY = 1_000_000
TIMEOUT = 60

PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>cURL Runner & Pretty Response Viewer</title>
<style>
  :root {
    color-scheme: dark;
    --bg: #0f1117;
    --panel: #161922;
    --panel-2: #1c202b;
    --border: #2a3040;
    --text: #e6eaf2;
    --muted: #8e98ad;
    --accent: #6ea8fe;
    --accent-dim: rgba(110, 168, 254, 0.14);
    --good: #4ade80;
    --good-bg: rgba(74, 222, 128, 0.12);
    --warn: #fbbf24;
    --warn-bg: rgba(251, 191, 36, 0.12);
    --bad: #f87171;
    --bad-bg: rgba(248, 113, 113, 0.12);

    --syn-key: #7dd3fc;
    --syn-str: #86efac;
    --syn-num: #fbbf24;
    --syn-bool: #f472b6;
    --syn-null: #94a3b8;
    --syn-punct: #64748b;
    --syn-tag: #7dd3fc;
    --syn-attr: #c4b5fd;

    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
    --sans: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif;
  }

  * { box-sizing: border-box; }

  body {
    margin: 0;
    min-height: 100vh;
    background: var(--bg);
    color: var(--text);
    font: 14px/1.5 var(--sans);
  }

  .app {
    max-width: 1180px;
    margin: 0 auto;
    padding: 22px 20px 48px;
    display: flex;
    flex-direction: column;
    gap: 16px;
  }

  header {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }

  .title-wrap h1 {
    margin: 0;
    font-size: 18px;
    font-weight: 650;
    letter-spacing: -0.01em;
    display: flex;
    align-items: center;
    gap: 8px;
  }

  .title-wrap p {
    margin: 2px 0 0;
    color: var(--muted);
    font-size: 13px;
  }

  .header-actions {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }

  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    overflow: hidden;
  }

  .card-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 10px 14px;
    background: var(--panel-2);
    border-bottom: 1px solid var(--border);
  }

  .card-label {
    font-size: 12px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: var(--muted);
    display: flex;
    align-items: center;
    gap: 10px;
  }

  .parsed-preview {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    font-family: var(--mono);
    font-size: 12px;
    text-transform: none;
    letter-spacing: 0;
    color: var(--text);
    max-width: 100%;
    overflow: hidden;
  }

  .method-pill {
    padding: 2px 7px;
    border-radius: 6px;
    font-weight: 700;
    font-size: 11px;
    background: var(--accent-dim);
    color: var(--accent);
    flex-shrink: 0;
  }

  .url-preview {
    color: var(--muted);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    max-width: 520px;
  }

  .btn-group {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
  }

  button, select {
    font: inherit;
    color: var(--text);
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 6px 11px;
    font-size: 12.5px;
    cursor: pointer;
    transition: border-color 0.15s, background 0.15s, opacity 0.15s;
  }

  button:hover:not(:disabled), select:hover {
    border-color: #3f4860;
    background: #232836;
  }

  button:focus-visible, select:focus-visible, textarea:focus-visible, input:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 1px;
  }

  button.primary {
    background: var(--accent);
    color: #0b101b;
    border-color: transparent;
    font-weight: 650;
    padding: 7px 16px;
    font-size: 13px;
  }

  button.primary:hover:not(:disabled) {
    background: #8bb9ff;
  }

  button.primary:disabled {
    opacity: 0.6;
    cursor: wait;
  }

  button.active {
    background: var(--accent-dim);
    border-color: rgba(110, 168, 254, 0.45);
    color: var(--accent);
  }

  .input-body {
    padding: 12px 14px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }

  textarea#curlInput {
    width: 100%;
    min-height: 150px;
    resize: vertical;
    background: var(--bg);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 12px;
    font: 13px/1.5 var(--mono);
    tab-size: 2;
  }

  .send-bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
  }

  .send-left, .send-right {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }

  .kbd-hint {
    color: var(--muted);
    font-size: 12px;
  }

  kbd {
    background: var(--panel-2);
    border: 1px solid var(--border);
    border-radius: 4px;
    padding: 1px 5px;
    font: 11px var(--mono);
    color: var(--text);
  }

  .notice {
    font-size: 12.5px;
    color: var(--warn);
    background: var(--warn-bg);
    border: 1px solid rgba(251, 191, 36, 0.25);
    border-radius: 8px;
    padding: 8px 11px;
    display: none;
  }
  .notice.visible { display: block; }

  .error-banner {
    font-size: 13px;
    color: var(--bad);
    background: var(--bad-bg);
    border: 1px solid rgba(248, 113, 113, 0.28);
    border-radius: 8px;
    padding: 10px 12px;
    display: none;
    white-space: pre-wrap;
  }
  .error-banner.visible { display: block; }

  /* Response status bar */
  .meta-badges {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }

  .badge {
    font: 600 12px/1 var(--mono);
    padding: 5px 9px;
    border-radius: 6px;
    background: var(--bg);
    border: 1px solid var(--border);
    color: var(--muted);
  }
  .badge.good { color: var(--good); background: var(--good-bg); border-color: rgba(74, 222, 128, 0.3); }
  .badge.warn { color: var(--warn); background: var(--warn-bg); border-color: rgba(251, 191, 36, 0.3); }
  .badge.bad  { color: var(--bad);  background: var(--bad-bg);  border-color: rgba(248, 113, 113, 0.3); }

  .toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 8px 14px;
    border-bottom: 1px solid var(--border);
    background: rgba(15, 17, 23, 0.45);
  }

  .tabs {
    display: flex;
    gap: 4px;
  }

  .tab {
    background: transparent;
    border: 1px solid transparent;
    color: var(--muted);
    padding: 5px 11px;
    border-radius: 7px;
    font-weight: 500;
  }
  .tab:hover { color: var(--text); background: var(--panel-2); border-color: transparent; }
  .tab.active {
    color: var(--accent);
    background: var(--accent-dim);
    border-color: rgba(110, 168, 254, 0.3);
  }

  .search-box {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .search-box input {
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 7px;
    color: var(--text);
    padding: 5px 9px;
    font-size: 12.5px;
    width: 190px;
  }

  .search-count {
    font: 11.5px var(--mono);
    color: var(--muted);
    min-width: 44px;
  }

  .viewer {
    min-height: 260px;
    max-height: 68vh;
    overflow: auto;
    background: var(--bg);
    padding: 14px 16px;
    font: 13px/1.55 var(--mono);
  }

  .viewer.nowrap pre, .viewer.nowrap .tree-root {
    white-space: pre;
    word-break: normal;
  }

  .viewer pre {
    margin: 0;
    white-space: pre-wrap;
    word-break: break-word;
  }

  .empty-state {
    color: var(--muted);
    font-family: var(--sans);
    padding: 48px 16px;
    text-align: center;
  }

  /* Syntax highlighting */
  .syn-key { color: var(--syn-key); }
  .syn-str { color: var(--syn-str); }
  .syn-num { color: var(--syn-num); }
  .syn-bool { color: var(--syn-bool); }
  .syn-null { color: var(--syn-null); font-style: italic; }
  .syn-punct { color: var(--syn-punct); }
  .syn-tag { color: var(--syn-tag); }
  .syn-attr { color: var(--syn-attr); }
  mark.hl {
    background: rgba(251, 191, 36, 0.35);
    color: #fff;
    border-radius: 2px;
    padding: 0 1px;
  }

  /* Collapsible JSON tree */
  .json-node { position: relative; }
  .json-line { display: block; white-space: pre-wrap; word-break: break-word; }
  .json-toggle {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 14px;
    height: 14px;
    margin-right: 3px;
    padding: 0;
    border: 0;
    background: transparent;
    color: var(--muted);
    font-size: 10px;
    line-height: 1;
    vertical-align: middle;
    cursor: pointer;
    border-radius: 3px;
  }
  .json-toggle:hover { color: var(--text); background: var(--panel-2); }
  .json-children {
    padding-left: 18px;
    border-left: 1px dashed rgba(142, 152, 173, 0.22);
    margin-left: 6px;
  }
  .json-summary {
    display: none;
    color: var(--muted);
    font-style: italic;
    font-size: 12px;
    margin: 0 4px;
  }
  .json-node.collapsed > .json-children,
  .json-node.collapsed > .json-close-line { display: none; }
  .json-node.collapsed > .json-line > .json-summary { display: inline; }

  /* Headers & Request table */
  table.kv-table {
    width: 100%;
    border-collapse: collapse;
    font: 12.5px/1.5 var(--mono);
  }
  table.kv-table th, table.kv-table td {
    text-align: left;
    padding: 7px 10px;
    border-bottom: 1px solid var(--border);
    vertical-align: top;
    word-break: break-word;
  }
  table.kv-table th {
    color: var(--syn-key);
    width: 240px;
    font-weight: 600;
  }
  table.kv-table tr:last-child td, table.kv-table tr:last-child th {
    border-bottom: 0;
  }
  .section-subhead {
    font: 600 11.5px var(--sans);
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: var(--muted);
    margin: 14px 0 6px;
  }
  .section-subhead:first-child { margin-top: 0; }

  iframe#htmlPreview {
    width: 100%;
    height: 440px;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: #fff;
  }

  @media (max-width: 680px) {
    .url-preview { max-width: 220px; }
    .search-box input { width: 130px; }
    table.kv-table th { width: 130px; }
  }
</style>
</head>
<body>
<div class="app">
  <header>
    <div class="title-wrap">
      <h1>cURL Runner</h1>
      <p>Paste any cURL command, execute it, and inspect a pretty formatted response.</p>
    </div>
    <div class="header-actions">
      <select id="historySelect" title="Recent commands">
        <option value="">History (empty)</option>
      </select>
      <button type="button" id="sampleGetBtn">Sample GET</button>
      <button type="button" id="samplePostBtn">Sample POST</button>
      <button type="button" id="clearBtn">Clear</button>
    </div>
  </header>

  <section class="card">
    <div class="card-head">
      <div class="card-label">
        <span>cURL Command</span>
        <span class="parsed-preview" id="parsedPreview" hidden>
          <span class="method-pill" id="previewMethod">GET</span>
          <span class="url-preview" id="previewUrl"></span>
        </span>
      </div>
      <div class="btn-group">
        <label for="execMode" style="font-size:12px;color:var(--muted);">Runner:</label>
        <select id="execMode" title="Choose how the cURL command is executed">
          <option value="fetch">Browser fetch</option>
          <option value="local">Local proxy (/run)</option>
        </select>
      </div>
    </div>

    <div class="input-body">
      <textarea id="curlInput" spellcheck="false" placeholder="curl -X POST https://httpbin.org/post \
  -H 'Content-Type: application/json' \
  -d '{&quot;hello&quot;:&quot;world&quot;}'"></textarea>

      <div id="parseNotice" class="notice"></div>
      <div id="errorBanner" class="error-banner"></div>

      <div class="send-bar">
        <div class="send-left">
          <button type="button" id="sendBtn" class="primary">Send Request</button>
          <span class="kbd-hint"><kbd>Ctrl</kbd>+<kbd>Enter</kbd> to send</span>
        </div>
        <div class="send-right">
          <span id="requestMeta" class="kbd-hint"></span>
        </div>
      </div>
    </div>
  </section>

  <section class="card">
    <div class="card-head">
      <div class="card-label">Response</div>
      <div class="meta-badges" id="metaBadges">
        <span class="badge" id="statusBadge">Ready</span>
      </div>
    </div>

    <div class="toolbar">
      <div class="tabs" role="tablist">
        <button type="button" class="tab active" data-tab="pretty">Pretty</button>
        <button type="button" class="tab" data-tab="raw">Raw</button>
        <button type="button" class="tab" data-tab="headers">Headers &amp; Request</button>
        <button type="button" class="tab" data-tab="preview" id="previewTabBtn" hidden>HTML Preview</button>
      </div>

      <div class="btn-group">
        <div class="search-box">
          <input type="search" id="searchInput" placeholder="Filter / highlight…">
          <span class="search-count" id="searchCount"></span>
        </div>
        <button type="button" id="treeToggleBtn" title="Toggle collapsible tree vs formatted code" hidden>Tree View</button>
        <button type="button" id="expandAllBtn" hidden>Expand All</button>
        <button type="button" id="collapseAllBtn" hidden>Collapse All</button>
        <button type="button" id="wrapBtn" class="active" title="Toggle line wrapping">Wrap</button>
        <button type="button" id="copyBtn">Copy</button>
        <button type="button" id="downloadBtn">Download</button>
      </div>
    </div>

    <div class="viewer" id="viewer">
      <div class="empty-state">Paste a <code>curl</code> command above and click <strong>Send Request</strong>.</div>
    </div>
  </section>
</div>

<script>
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const curlInput = $("curlInput");
  const sendBtn = $("sendBtn");
  const execMode = $("execMode");
  const parsedPreview = $("parsedPreview");
  const previewMethod = $("previewMethod");
  const previewUrl = $("previewUrl");
  const parseNotice = $("parseNotice");
  const errorBanner = $("errorBanner");
  const requestMeta = $("requestMeta");
  const metaBadges = $("metaBadges");
  const viewer = $("viewer");
  const searchInput = $("searchInput");
  const searchCount = $("searchCount");
  const treeToggleBtn = $("treeToggleBtn");
  const expandAllBtn = $("expandAllBtn");
  const collapseAllBtn = $("collapseAllBtn");
  const wrapBtn = $("wrapBtn");
  const copyBtn = $("copyBtn");
  const downloadBtn = $("downloadBtn");
  const previewTabBtn = $("previewTabBtn");
  const historySelect = $("historySelect");

  const HISTORY_KEY = "curl_runner_history_v1";
  const MAX_HISTORY = 20;

  // Auto-select local proxy mode only if actually served from a local HTTP origin with /run
  if (location.protocol.startsWith("http") && (location.hostname === "127.0.0.1" || location.hostname === "localhost") && location.port === "8787") {
    execMode.value = "local";
  }

  let state = {
    activeTab: "pretty",
    useJsonTree: true,
    wrap: true,
    lastResponse: null, // { status, statusText, timeMs, sizeBytes, headers, bodyText, contentType, format, prettyText, parsedJson, requestInfo }
  };

  // --- Tokenizer for bash & Windows cmd cURL commands ---
  function tokenizeCurl(input) {
    // Normalize Windows cmd line continuations (^\n) and bash line continuations (\\\n)
    let text = input
      .replace(/\r\n/g, "\n")
      .replace(/\r/g, "\n")
      .replace(/\^\n/g, " ")
      .replace(/\\\n/g, " ");

    const tokens = [];
    let buf = "";
    let hasToken = false;
    let i = 0;
    const n = text.length;

    const pushBuf = () => {
      if (hasToken) {
        tokens.push(buf);
        buf = "";
        hasToken = false;
      }
    };

    while (i < n) {
      const ch = text[i];

      if (/\s/.test(ch)) {
        pushBuf();
        i++;
        continue;
      }

      // ANSI-C quoting $'...'
      if (ch === "$" && text[i + 1] === "'") {
        hasToken = true;
        i += 2;
        while (i < n && text[i] !== "'") {
          if (text[i] === "\\" && i + 1 < n) {
            const next = text[i + 1];
            const map = { n: "\n", r: "\r", t: "\t", "\\": "\\", "'": "'", '"': '"' };
            if (next in map) {
              buf += map[next];
              i += 2;
            } else if (next === "x" && /^[0-9a-fA-F]{2}/.test(text.slice(i + 2, i + 4))) {
              buf += String.fromCharCode(parseInt(text.slice(i + 2, i + 4), 16));
              i += 4;
            } else {
              buf += next;
              i += 2;
            }
          } else {
            buf += text[i++];
          }
        }
        if (i >= n) throw new Error("Unclosed $'...' quote in cURL command.");
        i++; // skip closing '
        continue;
      }

      // Single-quoted string '...'
      if (ch === "'") {
        hasToken = true;
        i++;
        while (i < n && text[i] !== "'") {
          buf += text[i++];
        }
        if (i >= n) throw new Error("Unclosed single quote (') in cURL command.");
        i++;
        continue;
      }

      // Double-quoted string "..."
      if (ch === '"') {
        hasToken = true;
        i++;
        while (i < n && text[i] !== '"') {
          if (text[i] === "\\" && i + 1 < n) {
            const next = text[i + 1];
            if ('"\\$`'.includes(next)) {
              buf += next;
              i += 2;
              continue;
            }
            if (next === "n") { buf += "\n"; i += 2; continue; }
            if (next === "t") { buf += "\t"; i += 2; continue; }
          }
          // Windows cmd Copy as cURL escapes quotes as \" or ^"
          if (text[i] === "^" && i + 1 < n) {
            buf += text[i + 1];
            i += 2;
            continue;
          }
          buf += text[i++];
        }
        if (i >= n) throw new Error('Unclosed double quote (") in cURL command.');
        i++;
        continue;
      }

      // Backslash escape outside quotes
      if (ch === "\\" && i + 1 < n) {
        hasToken = true;
        buf += text[i + 1];
        i += 2;
        continue;
      }

      // Windows cmd caret escape outside quotes
      if (ch === "^" && i + 1 < n) {
        hasToken = true;
        buf += text[i + 1];
        i += 2;
        continue;
      }

      hasToken = true;
      buf += ch;
      i++;
    }

    pushBuf();
    return tokens;
  }

  // --- Parse tokenized curl args into an HTTP request object ---
  function parseCurlCommand(raw) {
    const trimmed = raw.trim();
    if (!trimmed) return null;

    const tokens = tokenizeCurl(trimmed);
    if (!tokens.length) return null;

    let idx = 0;
    const first = tokens[0].toLowerCase();
    if (first === "curl" || first === "curl.exe") {
      idx = 1;
    } else {
      throw new Error('Command must start with "curl".');
    }

    let url = "";
    let method = null;
    const headers = {};
    const dataParts = [];
    const urlEncodeParts = [];
    const formParts = [];
    let isGetMode = false;
    const warnings = [];
    const forbiddenBrowserHeaders = new Set([
      "host", "content-length", "connection", "accept-encoding",
      "user-agent", "referer", "origin", "cookie"
    ]);
    const strippedHeaders = [];

    const takeArg = (flag, inlineVal) => {
      if (inlineVal !== undefined && inlineVal !== "") return inlineVal;
      if (idx + 1 >= tokens.length) {
        throw new Error(`Missing value after ${flag}`);
      }
      return tokens[++idx];
    };

    for (; idx < tokens.length; idx++) {
      const tok = tokens[idx];

      // Handle --flag=value
      let flag = tok;
      let eqVal;
      if (tok.startsWith("--") && tok.includes("=")) {
        const eqIdx = tok.indexOf("=");
        flag = tok.slice(0, eqIdx);
        eqVal = tok.slice(eqIdx + 1);
      }

      if (flag === "-X" || flag === "--request") {
        method = takeArg(flag, eqVal).toUpperCase();
      } else if (flag === "-H" || flag === "--header") {
        const rawHdr = takeArg(flag, eqVal);
        const colon = rawHdr.indexOf(":");
        if (colon !== -1) {
          const name = rawHdr.slice(0, colon).trim();
          const val = rawHdr.slice(colon + 1).trim();
          if (name) headers[name] = val;
        }
      } else if (
        flag === "-d" || flag === "--data" || flag === "--data-raw" ||
        flag === "--data-ascii" || flag === "--data-binary"
      ) {
        dataParts.push(takeArg(flag, eqVal));
      } else if (flag === "--data-urlencode") {
        urlEncodeParts.push(takeArg(flag, eqVal));
      } else if (flag === "-F" || flag === "--form" || flag === "--form-string") {
        formParts.push(takeArg(flag, eqVal));
      } else if (flag === "-G" || flag === "--get") {
        isGetMode = true;
      } else if (flag === "--url") {
        url = takeArg(flag, eqVal);
      } else if (flag === "-u" || flag === "--user") {
        const creds = takeArg(flag, eqVal);
        headers["Authorization"] = "Basic " + btoa(unescape(encodeURIComponent(creds)));
      } else if (flag === "-A" || flag === "--user-agent") {
        headers["User-Agent"] = takeArg(flag, eqVal);
      } else if (flag === "-e" || flag === "--referer") {
        headers["Referer"] = takeArg(flag, eqVal);
      } else if (flag === "-b" || flag === "--cookie") {
        headers["Cookie"] = takeArg(flag, eqVal);
      } else if (
        flag === "--connect-timeout" || flag === "-m" || flag === "--max-time" ||
        flag === "-o" || flag === "--output" || flag === "-w" || flag === "--write-out" ||
        flag === "-x" || flag === "--proxy" || flag === "--resolve" || flag === "--interface"
      ) {
        takeArg(flag, eqVal); // consume value
      } else if (
        flag === "-s" || flag === "--silent" || flag === "-S" || flag === "--show-error" ||
        flag === "-v" || flag === "--verbose" || flag === "-i" || flag === "--include" ||
        flag === "-L" || flag === "--location" || flag === "-k" || flag === "--insecure" ||
        flag === "--compressed" || flag === "-I" || flag === "--head" ||
        flag === "--http1.1" || flag === "--http2" || flag === "-f" || flag === "--fail"
      ) {
        if (flag === "-I" || flag === "--head") method = method || "HEAD";
      } else if (!tok.startsWith("-") && !url) {
        url = tok;
      } else if (tok.startsWith("-") && tok.length > 2 && !tok.startsWith("--")) {
        // Combined short flags like -sSL or -XPOST
        if (tok.startsWith("-X")) {
          method = tok.slice(2).toUpperCase();
        } else if (tok.startsWith("-H")) {
          const rawHdr = tok.slice(2);
          const colon = rawHdr.indexOf(":");
          if (colon !== -1) headers[rawHdr.slice(0, colon).trim()] = rawHdr.slice(colon + 1).trim();
        } else if (tok.startsWith("-d")) {
          dataParts.push(tok.slice(2));
        }
      }
    }

    if (!url) {
      throw new Error("Could not find a URL in the cURL command.");
    }
    if (!/^https?:\/\//i.test(url)) {
      url = "https://" + url;
    }

    // Encode --data-urlencode parts
    const encodedParts = urlEncodeParts.map((part) => {
      const eq = part.indexOf("=");
      if (eq === -1) return encodeURIComponent(part);
      const k = part.slice(0, eq);
      const v = part.slice(eq + 1);
      return `${encodeURIComponent(k)}=${encodeURIComponent(v)}`;
    });

    const allData = [...dataParts, ...encodedParts];

    if (isGetMode) {
      method = "GET";
      if (allData.length) {
        const sep = url.includes("?") ? "&" : "?";
        url += sep + allData.join("&");
      }
    }

    let body = null;
    if (!isGetMode) {
      if (formParts.length) {
        const fd = new FormData();
        for (const fp of formParts) {
          const eq = fp.indexOf("=");
          if (eq !== -1) {
            fd.append(fp.slice(0, eq), fp.slice(eq + 1));
          }
        }
        body = fd;
        method = method || "POST";
      } else if (allData.length) {
        body = allData.join("&");
        method = method || "POST";
      }
    }

    method = method || "GET";

    // Prepare fetch-safe headers
    const fetchHeaders = {};
    for (const [k, v] of Object.entries(headers)) {
      if (forbiddenBrowserHeaders.has(k.toLowerCase())) {
        strippedHeaders.push(k);
      } else {
        fetchHeaders[k] = v;
      }
    }

    if (typeof body === "string" && !Object.keys(fetchHeaders).some((k) => k.toLowerCase() === "content-type")) {
      // curl defaults to application/x-www-form-urlencoded when -d is passed without Content-Type
      fetchHeaders["Content-Type"] = "application/x-www-form-urlencoded";
    }

    if (strippedHeaders.length && execMode.value === "fetch") {
      warnings.push(
        `Browser fetch cannot override restricted header(s): ${strippedHeaders.join(", ")}. Switch Runner to "Local proxy (/run)" if you need them.`
      );
    }

    return { url, method, headers, fetchHeaders, body, warnings };
  }

  // --- Formatting & Syntax Highlighting ---
  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatBytes(bytes) {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  }

  function highlightJsonText(jsonStr) {
    // Tokenize formatted JSON string safely
    const tokenRe = /("(?:\\u[a-fA-F0-9]{4}|\\[^u]|[^\\"])*"(\s*:)?|\b(?:true|false|null)\b|-?\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|[{}\[\],:])/g;
    let out = "";
    let last = 0;
    let match;
    while ((match = tokenRe.exec(jsonStr)) !== null) {
      if (match.index > last) {
        out += escapeHtml(jsonStr.slice(last, match.index));
      }
      const tok = match[0];
      if (tok.startsWith('"')) {
        if (match[2]) {
          // Key + colon
          const colonIdx = tok.lastIndexOf(":");
          const keyPart = tok.slice(0, colonIdx);
          const rest = tok.slice(colonIdx);
          out += `<span class="syn-key">${escapeHtml(keyPart)}</span><span class="syn-punct">${escapeHtml(rest)}</span>`;
        } else {
          out += `<span class="syn-str">${escapeHtml(tok)}</span>`;
        }
      } else if (tok === "true" || tok === "false") {
        out += `<span class="syn-bool">${tok}</span>`;
      } else if (tok === "null") {
        out += `<span class="syn-null">null</span>`;
      } else if (/^[{}\[\],:]$/.test(tok)) {
        out += `<span class="syn-punct">${tok}</span>`;
      } else {
        out += `<span class="syn-num">${escapeHtml(tok)}</span>`;
      }
      last = tokenRe.lastIndex;
    }
    if (last < jsonStr.length) {
      out += escapeHtml(jsonStr.slice(last));
    }
    return out;
  }

  function prettyXmlHtml(raw) {
    const cleaned = raw.replace(/>\s+</g, "><").trim();
    const parts = cleaned.split(/(<[^>]+>)/g).filter((p) => p.length > 0);
    let indent = 0;
    const lines = [];
    const voidTags = /^<(?:area|base|br|col|embed|hr|img|input|link|meta|param|source|track|wbr)\b/i;

    for (const part of parts) {
      if (part.startsWith("</")) {
        indent = Math.max(0, indent - 1);
        lines.push("  ".repeat(indent) + part);
      } else if (part.startsWith("<?") || part.startsWith("<!")) {
        lines.push("  ".repeat(indent) + part);
      } else if (part.startsWith("<")) {
        lines.push("  ".repeat(indent) + part);
        if (!part.endsWith("/>") && !voidTags.test(part)) {
          indent++;
        }
      } else {
        const txt = part.trim();
        if (txt) lines.push("  ".repeat(indent) + txt);
      }
    }
    return lines.join("\n");
  }

  function highlightXmlHtml(pretty) {
    return escapeHtml(pretty).replace(
      /(&lt;\/?)([a-zA-Z0-9:_-]+)([\s\S]*?)(\/?&gt;)/g,
      (_, open, tag, attrs, close) => {
        const coloredAttrs = attrs.replace(
          /([a-zA-Z0-9:_-]+)(=)(&quot;[^&]*&quot;|'[^']*')/g,
          '<span class="syn-attr">$1</span><span class="syn-punct">$2</span><span class="syn-str">$3</span>'
        );
        return `<span class="syn-punct">${open}</span><span class="syn-tag">${tag}</span>${coloredAttrs}<span class="syn-punct">${close}</span>`;
      }
    );
  }

  // Collapsible JSON DOM tree builder
  function buildJsonTree(value, keyName = null, isLast = true) {
    const comma = isLast ? "" : '<span class="syn-punct">,</span>';
    const keyHtml = keyName !== null
      ? `<span class="syn-key">"${escapeHtml(keyName)}"</span><span class="syn-punct">: </span>`
      : "";

    if (value === null || typeof value !== "object") {
      let valHtml;
      if (value === null) valHtml = '<span class="syn-null">null</span>';
      else if (typeof value === "boolean") valHtml = `<span class="syn-bool">${value}</span>`;
      else if (typeof value === "number") valHtml = `<span class="syn-num">${value}</span>`;
      else valHtml = `<span class="syn-str">"${escapeHtml(value)}"</span>`;

      const line = document.createElement("span");
      line.className = "json-line";
      line.innerHTML = `<span style="display:inline-block;width:17px;"></span>${keyHtml}${valHtml}${comma}`;
      return line;
    }

    const isArray = Array.isArray(value);
    const entries = isArray ? value : Object.entries(value);
    const count = isArray ? value.length : entries.length;
    const openChar = isArray ? "[" : "{";
    const closeChar = isArray ? "]" : "}";

    if (count === 0) {
      const line = document.createElement("span");
      line.className = "json-line";
      line.innerHTML = `<span style="display:inline-block;width:17px;"></span>${keyHtml}<span class="syn-punct">${openChar}${closeChar}</span>${comma}`;
      return line;
    }

    const node = document.createElement("div");
    node.className = "json-node";

    const openLine = document.createElement("div");
    openLine.className = "json-line";

    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "json-toggle";
    toggle.textContent = "▼";
    toggle.title = "Collapse / Expand";
    toggle.addEventListener("click", () => {
      const collapsed = node.classList.toggle("collapsed");
      toggle.textContent = collapsed ? "▶" : "▼";
    });

    const summaryText = isArray ? `${count} item${count === 1 ? "" : "s"}` : `${count} key${count === 1 ? "" : "s"}`;
    const openSpan = document.createElement("span");
    openSpan.innerHTML = `${keyHtml}<span class="syn-punct">${openChar}</span><span class="json-summary">${summaryText} ${closeChar}${isLast ? "" : ","}</span>`;

    openLine.appendChild(toggle);
    openLine.appendChild(openSpan);
    node.appendChild(openLine);

    const childrenWrap = document.createElement("div");
    childrenWrap.className = "json-children";

    if (isArray) {
      value.forEach((item, idx) => {
        childrenWrap.appendChild(buildJsonTree(item, null, idx === value.length - 1));
      });
    } else {
      entries.forEach(([k, v], idx) => {
        childrenWrap.appendChild(buildJsonTree(v, k, idx === entries.length - 1));
      });
    }
    node.appendChild(childrenWrap);

    const closeLine = document.createElement("div");
    closeLine.className = "json-line json-close-line";
    closeLine.innerHTML = `<span style="display:inline-block;width:17px;"></span><span class="syn-punct">${closeChar}</span>${comma}`;
    node.appendChild(closeLine);

    return node;
  }

  function applySearchHighlight(container, query) {
    if (!query) {
      searchCount.textContent = "";
      return;
    }
    const qLower = query.toLowerCase();
    let matches = 0;

    // Walk text nodes and wrap matches in <mark class="hl">
    const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
    const textNodes = [];
    let n;
    while ((n = walker.nextNode())) {
      if (n.nodeValue && n.nodeValue.toLowerCase().includes(qLower)) {
        textNodes.push(n);
      }
    }

    for (const node of textNodes) {
      const text = node.nodeValue;
      const lower = text.toLowerCase();
      const frag = document.createDocumentFragment();
      let pos = 0;
      let idx;
      while ((idx = lower.indexOf(qLower, pos)) !== -1) {
        if (idx > pos) frag.appendChild(document.createTextNode(text.slice(pos, idx)));
        const mark = document.createElement("mark");
        mark.className = "hl";
        mark.textContent = text.slice(idx, idx + query.length);
        frag.appendChild(mark);
        matches++;
        pos = idx + query.length;
      }
      if (pos < text.length) frag.appendChild(document.createTextNode(text.slice(pos)));
      node.parentNode.replaceChild(frag, node);
    }

    searchCount.textContent = matches ? `${matches} hit${matches === 1 ? "" : "s"}` : "0 hits";
  }

  function splitLeadingHttpHeaders(raw) {
    let remaining = raw.replace(/\r\n/g, "\n");
    let status = null;
    let statusText = "";
    const headers = {};
    let contentType = "";
    let matchedAny = false;

    while (/^HTTP\/\d(?:\.\d)?\s+\d{3}/i.test(remaining.trimStart())) {
      const trimmedStart = remaining.trimStart();
      const sepMatch = /\n\n/.exec(trimmedStart);
      if (!sepMatch) break;
      const block = trimmedStart.slice(0, sepMatch.index);
      const lines = block.split("\n").filter((l) => l.trim());
      if (!lines.length) break;
      matchedAny = true;

      const statusParts = lines[0].trim().split(/\s+/);
      if (statusParts.length >= 2 && /^\d{3}$/.test(statusParts[1])) {
        status = parseInt(statusParts[1], 10);
        statusText = statusParts.slice(2).join(" ");
      }
      for (const k of Object.keys(headers)) delete headers[k];
      contentType = "";
      for (let i = 1; i < lines.length; i++) {
        const colon = lines[i].indexOf(":");
        if (colon !== -1) {
          const k = lines[i].slice(0, colon).trim();
          const v = lines[i].slice(colon + 1).trim();
          if (k) {
            headers[k] = headers[k] ? `${headers[k]}, ${v}` : v;
            if (k.toLowerCase() === "content-type") contentType = v;
          }
        }
      }
      remaining = trimmedStart.slice(sepMatch.index + 2);
    }

    // Fallback: header-only block without HTTP/ status line followed by blank line and JSON/XML
    if (!matchedAny) {
      const sepMatch = /\n\n/.exec(remaining);
      if (sepMatch) {
        const head = remaining.slice(0, sepMatch.index).trim();
        const tail = remaining.slice(sepMatch.index + 2).trim();
        const headLines = head.split("\n");
        const looksLikeHeaders = headLines.length > 0 && headLines.every((l) => /^[A-Za-z0-9-]+:\s*/.test(l.trim()));
        if (looksLikeHeaders && (tail.startsWith("{") || tail.startsWith("[") || tail.startsWith("<"))) {
          matchedAny = true;
          for (const line of headLines) {
            const colon = line.indexOf(":");
            const k = line.slice(0, colon).trim();
            const v = line.slice(colon + 1).trim();
            if (k) {
              headers[k] = headers[k] ? `${headers[k]}, ${v}` : v;
              if (k.toLowerCase() === "content-type") contentType = v;
            }
          }
          remaining = tail;
        }
      }
    }

    return { matched: matchedAny, body: remaining, status, statusText, headers, contentType };
  }

  function detectAndFormat(text, contentType) {
    const split = splitLeadingHttpHeaders(text);
    const bodyText = split.matched ? split.body : text;
    const trimmed = bodyText.trim();
    const ct = (contentType || split.contentType || "").toLowerCase();

    // Try JSON first if content-type hints JSON or text looks like JSON
    if (ct.includes("json") || trimmed.startsWith("{") || trimmed.startsWith("[")) {
      try {
        const parsed = JSON.parse(trimmed);
        return {
          format: "json",
          parsedJson: parsed,
          prettyText: JSON.stringify(parsed, null, 2),
        };
      } catch (_) {}

      // Try NDJSON / newline-separated JSON objects
      const lines = trimmed.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
      if (lines.length > 1) {
        try {
          const parsedLines = lines.map((l) => JSON.parse(l));
          return {
            format: "json",
            parsedJson: parsedLines,
            prettyText: JSON.stringify(parsedLines, null, 2),
          };
        } catch (_) {}
      }
    }

    // Try XML / HTML
    if (ct.includes("html") || ct.includes("xml") || ct.includes("svg") || /^<(!DOCTYPE|html|xml|\?xml|[a-zA-Z])/i.test(trimmed)) {
      const isHtml = ct.includes("html") || /^<(!DOCTYPE\s+html|html)/i.test(trimmed);
      return {
        format: isHtml ? "html" : "xml",
        parsedJson: null,
        prettyText: prettyXmlHtml(trimmed),
      };
    }

    return {
      format: "text",
      parsedJson: null,
      prettyText: bodyText,
    };
  }

  // --- Rendering ---
  function renderResponse() {
    const res = state.lastResponse;
    viewer.className = state.wrap ? "viewer" : "viewer nowrap";

    if (!res) {
      previewTabBtn.hidden = true;
      treeToggleBtn.hidden = true;
      expandAllBtn.hidden = true;
      collapseAllBtn.hidden = true;
      return;
    }

    previewTabBtn.hidden = res.format !== "html";

    const isTreeActive = state.activeTab === "pretty" && res.format === "json" && state.useJsonTree;
    treeToggleBtn.hidden = !(state.activeTab === "pretty" && res.format === "json");
    treeToggleBtn.classList.toggle("active", state.useJsonTree);
    expandAllBtn.hidden = !isTreeActive;
    collapseAllBtn.hidden = !isTreeActive;

    viewer.innerHTML = "";
    const query = searchInput.value.trim();

    if (state.activeTab === "pretty") {
      if (!res.bodyText) {
        viewer.innerHTML = '<div class="empty-state">(empty response body)</div>';
        searchCount.textContent = "";
        return;
      }
      if (res.format === "json") {
        if (state.useJsonTree) {
          const treeRoot = document.createElement("div");
          treeRoot.className = "tree-root";
          treeRoot.appendChild(buildJsonTree(res.parsedJson));
          viewer.appendChild(treeRoot);
        } else {
          const pre = document.createElement("pre");
          pre.innerHTML = highlightJsonText(res.prettyText);
          viewer.appendChild(pre);
        }
      } else if (res.format === "html" || res.format === "xml") {
        const pre = document.createElement("pre");
        pre.innerHTML = highlightXmlHtml(res.prettyText);
        viewer.appendChild(pre);
      } else {
        const pre = document.createElement("pre");
        pre.textContent = res.prettyText;
        viewer.appendChild(pre);
      }
      applySearchHighlight(viewer, query);
    } else if (state.activeTab === "raw") {
      const pre = document.createElement("pre");
      pre.textContent = res.bodyText || "(empty response body)";
      viewer.appendChild(pre);
      applySearchHighlight(viewer, query);
    } else if (state.activeTab === "headers") {
      const wrap = document.createElement("div");
      const h1 = document.createElement("div");
      h1.className = "section-subhead";
      h1.textContent = "Response Headers";
      wrap.appendChild(h1);

      const resHeaders = Object.entries(res.headers || {});
      if (resHeaders.length) {
        const tbl = document.createElement("table");
        tbl.className = "kv-table";
        for (const [k, v] of resHeaders) {
          const tr = document.createElement("tr");
          tr.innerHTML = `<th>${escapeHtml(k)}</th><td>${escapeHtml(v)}</td>`;
          tbl.appendChild(tr);
        }
        wrap.appendChild(tbl);
      } else {
        const p = document.createElement("p");
        p.style.color = "var(--muted)";
        p.textContent = "No response headers exposed (or running via local curl stdout).";
        wrap.appendChild(p);
      }

      if (res.requestInfo) {
        const h2 = document.createElement("div");
        h2.className = "section-subhead";
        h2.textContent = "Parsed Request";
        wrap.appendChild(h2);

        const reqTbl = document.createElement("table");
        reqTbl.className = "kv-table";
        const rows = [
          ["Method", res.requestInfo.method],
          ["URL", res.requestInfo.url],
          ...Object.entries(res.requestInfo.headers).map(([k, v]) => [`Header: ${k}`, v]),
        ];
        if (typeof res.requestInfo.body === "string") {
          rows.push(["Body", res.requestInfo.body]);
        } else if (res.requestInfo.body instanceof FormData) {
          rows.push(["Body", "(multipart/form-data)"]);
        }
        for (const [k, v] of rows) {
          const tr = document.createElement("tr");
          tr.innerHTML = `<th>${escapeHtml(k)}</th><td>${escapeHtml(v)}</td>`;
          reqTbl.appendChild(tr);
        }
        wrap.appendChild(reqTbl);
      }

      viewer.appendChild(wrap);
      applySearchHighlight(viewer, query);
    } else if (state.activeTab === "preview") {
      const iframe = document.createElement("iframe");
      iframe.id = "htmlPreview";
      iframe.sandbox = "";
      iframe.srcdoc = res.bodyText || "";
      viewer.appendChild(iframe);
      searchCount.textContent = "";
    }
  }

  function renderMetaBadges(res) {
    metaBadges.innerHTML = "";
    const addBadge = (text, cls = "") => {
      const span = document.createElement("span");
      span.className = `badge ${cls}`.trim();
      span.textContent = text;
      metaBadges.appendChild(span);
    };

    if (res.status !== null && res.status !== undefined) {
      const cls = res.status >= 200 && res.status < 300 ? "good" : res.status >= 400 ? "bad" : "warn";
      addBadge(`${res.status} ${res.statusText || ""}`.trim(), cls);
      if (res.exitCode !== undefined && res.exitCode !== 0) {
        addBadge(`exit ${res.exitCode}`, "bad");
      }
    } else if (res.exitCode !== undefined) {
      addBadge(`exit ${res.exitCode}`, res.exitCode === 0 ? "good" : "bad");
    }

    if (res.timeMs !== undefined) addBadge(`${res.timeMs} ms`);
    if (res.sizeBytes !== undefined) addBadge(formatBytes(res.sizeBytes));
    if (res.format) addBadge(res.format.toUpperCase());
  }

  // --- Live parse preview ---
  function updateParsedPreview() {
    parseNotice.classList.remove("visible");
    errorBanner.classList.remove("visible");
    const val = curlInput.value.trim();
    if (!val) {
      parsedPreview.hidden = true;
      requestMeta.textContent = "";
      return;
    }
    try {
      const parsed = parseCurlCommand(val);
      if (!parsed) {
        parsedPreview.hidden = true;
        return;
      }
      parsedPreview.hidden = false;
      previewMethod.textContent = parsed.method;
      previewUrl.textContent = parsed.url;
      const hCount = Object.keys(parsed.headers).length;
      requestMeta.textContent = `${hCount} header${hCount === 1 ? "" : "s"}${parsed.body ? " · has body" : ""}`;
      if (parsed.warnings.length) {
        parseNotice.textContent = parsed.warnings.join(" ");
        parseNotice.classList.add("visible");
      }
    } catch (err) {
      parsedPreview.hidden = true;
      requestMeta.textContent = err.message;
    }
  }

  // --- History ---
  function loadHistory() {
    try {
      return JSON.parse(localStorage.getItem(HISTORY_KEY) || "[]");
    } catch (_) {
      return [];
    }
  }

  function saveToHistory(cmd, method, url) {
    const list = loadHistory().filter((item) => item.cmd !== cmd);
    list.unshift({ cmd, label: `${method} ${url}`, ts: Date.now() });
    if (list.length > MAX_HISTORY) list.length = MAX_HISTORY;
    try {
      localStorage.setItem(HISTORY_KEY, JSON.stringify(list));
    } catch (_) {}
    renderHistoryDropdown();
  }

  function renderHistoryDropdown() {
    const list = loadHistory();
    historySelect.innerHTML = "";
    const def = document.createElement("option");
    def.value = "";
    def.textContent = list.length ? `History (${list.length})` : "History (empty)";
    historySelect.appendChild(def);

    list.forEach((item, idx) => {
      const opt = document.createElement("option");
      opt.value = String(idx);
      opt.textContent = item.label.length > 68 ? item.label.slice(0, 65) + "…" : item.label;
      historySelect.appendChild(opt);
    });
  }

  // --- Execute request ---
  async function executeRequest() {
    errorBanner.classList.remove("visible");
    const raw = curlInput.value.trim();
    if (!raw) {
      errorBanner.textContent = "Paste a cURL command first.";
      errorBanner.classList.add("visible");
      return;
    }

    let parsed;
    try {
      parsed = parseCurlCommand(raw);
    } catch (err) {
      errorBanner.textContent = err.message;
      errorBanner.classList.add("visible");
      return;
    }

    sendBtn.disabled = true;
    sendBtn.textContent = "Sending…";
    metaBadges.innerHTML = '<span class="badge">Loading…</span>';

    const t0 = performance.now();

    try {
      if (execMode.value === "local") {
        const isLocalProxyOrigin = location.protocol.startsWith("http") && (location.hostname === "127.0.0.1" || location.hostname === "localhost") && location.port === "8787";
        const endpoint = isLocalProxyOrigin ? "/run" : "http://127.0.0.1:8787/run";
        const res = await fetch(endpoint, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ command: raw }),
        });
        const data = await res.json();
        const elapsed = Math.round(performance.now() - t0);
        if (!res.ok) {
          throw new Error(data.error || "Local runner failed");
        }
        const rawStdout = data.stdout || "";
        const rawStderr = data.stderr || "";
        if (rawStderr) {
          errorBanner.textContent = rawStderr;
          errorBanner.classList.add("visible");
        }
        const extracted = splitLeadingHttpHeaders(rawStdout);
        const respHeaders = (data.headers && Object.keys(data.headers).length) ? data.headers : extracted.headers;
        const contentType = data.content_type || extracted.contentType || respHeaders["content-type"] || respHeaders["Content-Type"] || "";
        const formatted = detectAndFormat(extracted.matched ? extracted.body : rawStdout, contentType);
        const displayRaw = rawStdout || rawStderr;
        state.lastResponse = {
          status: data.status ?? extracted.status ?? null,
          statusText: data.status_text || extracted.statusText || "",
          exitCode: data.exit_code,
          timeMs: data.time_ms ?? elapsed,
          sizeBytes: new Blob([displayRaw]).size,
          headers: respHeaders,
          bodyText: displayRaw,
          contentType,
          format: rawStderr && !rawStdout ? "text" : formatted.format,
          prettyText: rawStderr && !rawStdout ? rawStderr : formatted.prettyText,
          parsedJson: formatted.parsedJson,
          requestInfo: parsed,
        };
      } else {
        const fetchOpts = {
          method: parsed.method,
          headers: parsed.fetchHeaders,
        };
        if (parsed.body !== null && parsed.method !== "GET" && parsed.method !== "HEAD") {
          fetchOpts.body = parsed.body;
        }

        const res = await fetch(parsed.url, fetchOpts);
        const bodyText = await res.text();
        const elapsed = Math.round(performance.now() - t0);

        const respHeaders = {};
        res.headers.forEach((v, k) => { respHeaders[k] = v; });
        const contentType = res.headers.get("content-type") || "";
        const formatted = detectAndFormat(bodyText, contentType);

        state.lastResponse = {
          status: res.status,
          statusText: res.statusText,
          timeMs: elapsed,
          sizeBytes: new Blob([bodyText]).size,
          headers: respHeaders,
          bodyText,
          contentType,
          format: formatted.format,
          prettyText: formatted.prettyText,
          parsedJson: formatted.parsedJson,
          requestInfo: parsed,
        };
      }

      saveToHistory(raw, parsed.method, parsed.url);
      renderMetaBadges(state.lastResponse);

      if (state.activeTab === "preview" && state.lastResponse.format !== "html") {
        switchTab("pretty");
      } else {
        renderResponse();
      }
    } catch (err) {
      const elapsed = Math.round(performance.now() - t0);
      metaBadges.innerHTML = `<span class="badge bad">Error</span><span class="badge">${elapsed} ms</span>`;
      let msg = err && err.message ? err.message : String(err);
      if (execMode.value === "fetch" && msg.includes("Failed to fetch")) {
        msg += "\n\nTip: Browser requests are subject to CORS. Run `python app.py` in d:\\postman (or open http://127.0.0.1:8787) and switch Runner to \"Local proxy (/run)\" to bypass CORS.";
      } else if (execMode.value === "local" && msg.includes("Failed to fetch")) {
        msg += "\n\nTip: Could not reach http://127.0.0.1:8787/run. Start the local server first with `python app.py`.";
      }
      errorBanner.textContent = msg;
      errorBanner.classList.add("visible");
    } finally {
      sendBtn.disabled = false;
      sendBtn.textContent = "Send Request";
    }
  }

  function switchTab(tabName) {
    state.activeTab = tabName;
    document.querySelectorAll(".tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tabName);
    });
    renderResponse();
  }

  // --- Event wiring ---
  curlInput.addEventListener("input", updateParsedPreview);
  execMode.addEventListener("change", updateParsedPreview);
  sendBtn.addEventListener("click", executeRequest);

  curlInput.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
      e.preventDefault();
      executeRequest();
    }
  });

  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  searchInput.addEventListener("input", renderResponse);

  treeToggleBtn.addEventListener("click", () => {
    state.useJsonTree = !state.useJsonTree;
    renderResponse();
  });

  expandAllBtn.addEventListener("click", () => {
    viewer.querySelectorAll(".json-node.collapsed").forEach((el) => {
      el.classList.remove("collapsed");
      const btn = el.querySelector(":scope > .json-line > .json-toggle");
      if (btn) btn.textContent = "▼";
    });
  });

  collapseAllBtn.addEventListener("click", () => {
    viewer.querySelectorAll(".json-node").forEach((el, idx) => {
      if (idx === 0) return; // keep root open
      el.classList.add("collapsed");
      const btn = el.querySelector(":scope > .json-line > .json-toggle");
      if (btn) btn.textContent = "▶";
    });
  });

  wrapBtn.addEventListener("click", () => {
    state.wrap = !state.wrap;
    wrapBtn.classList.toggle("active", state.wrap);
    renderResponse();
  });

  copyBtn.addEventListener("click", async () => {
    if (!state.lastResponse) return;
    const text = state.activeTab === "raw" ? state.lastResponse.bodyText : state.lastResponse.prettyText;
    try {
      await navigator.clipboard.writeText(text || "");
      const old = copyBtn.textContent;
      copyBtn.textContent = "Copied!";
      setTimeout(() => { copyBtn.textContent = old; }, 1200);
    } catch (_) {}
  });

  downloadBtn.addEventListener("click", () => {
    if (!state.lastResponse) return;
    const ext = state.lastResponse.format === "json" ? "json" : state.lastResponse.format === "html" ? "html" : state.lastResponse.format === "xml" ? "xml" : "txt";
    const text = state.activeTab === "raw" ? state.lastResponse.bodyText : state.lastResponse.prettyText;
    const blob = new Blob([text || ""], { type: "text/plain;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `response.${ext}`;
    a.click();
    URL.revokeObjectURL(a.href);
  });

  historySelect.addEventListener("change", () => {
    const idx = historySelect.value;
    if (idx === "") return;
    const list = loadHistory();
    if (list[idx]) {
      curlInput.value = list[idx].cmd;
      updateParsedPreview();
    }
    historySelect.value = "";
  });

  $("sampleGetBtn").addEventListener("click", () => {
    curlInput.value = `curl "https://jsonplaceholder.typicode.com/posts/1" \\\n  -H "Accept: application/json"`;
    updateParsedPreview();
  });

  $("samplePostBtn").addEventListener("click", () => {
    curlInput.value = `curl -X POST "https://httpbin.org/post" \\\n  -H "Content-Type: application/json" \\\n  -d '{"name":"Ada Lovelace","role":"Engineer","tags":["api","curl"]}'`;
    updateParsedPreview();
  });

  $("clearBtn").addEventListener("click", () => {
    curlInput.value = "";
    state.lastResponse = null;
    metaBadges.innerHTML = '<span class="badge">Ready</span>';
    viewer.innerHTML = '<div class="empty-state">Paste a <code>curl</code> command above and click <strong>Send Request</strong>.</div>';
    searchInput.value = "";
    searchCount.textContent = "";
    updateParsedPreview();
  });

  renderHistoryDropdown();
  updateParsedPreview();
})();
</script>
</body>
</html>
"""

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        print("[%s] %s" % (self.log_date_time_string(), fmt % args))

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        self._send(204, b"", "text/plain; charset=utf-8")

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path not in ("/", "/index.html"):
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        index_file = Path(__file__).with_name("index.html")
        body = index_file.read_bytes() if index_file.is_file() else PAGE.encode("utf-8")
        self._send(200, body, "text/html; charset=utf-8")

    def do_POST(self) -> None:
        if self.path.split("?", 1)[0] != "/run":
            self._json(404, {"error": "not found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            self._json(400, {"error": "Body is empty or too large."})
            return
        try:
            payload = json.loads(self.rfile.read(length))
        except json.JSONDecodeError:
            self._json(400, {"error": "Expected JSON."})
            return
        command = str(payload.get("command") or "").strip()
        try:
            args = parse_shell_words(command)
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        if not args or args[0].lower() not in ("curl", "curl.exe"):
            self._json(400, {"error": "The command must start with curl."})
            return
        args[0] = "curl.exe"
        flags = {a.lower().split("=", 1)[0] for a in args}
        if "-s" not in flags and "--silent" not in flags:
            args.insert(1, "--show-error")
            args.insert(1, "--silent")

        header_tmp_path: str | None = None
        has_dump_header = any(
            a == "-D" or a.startswith("-D") or a == "--dump-header" or a.startswith("--dump-header=")
            for a in args[1:]
        )
        if not has_dump_header:
            fd, header_tmp_path = tempfile.mkstemp(prefix="curl_hdr_", suffix=".txt")
            os.close(fd)
            args.insert(1, header_tmp_path)
            args.insert(1, "--dump-header")

        t0 = time.perf_counter()
        try:
            completed = subprocess.run(
                args,
                shell=False,
                capture_output=True,
                text=True,
                timeout=TIMEOUT,
                encoding="utf-8",
                errors="replace",
            )
        except subprocess.TimeoutExpired:
            if header_tmp_path and os.path.exists(header_tmp_path):
                try:
                    os.remove(header_tmp_path)
                except OSError:
                    pass
            self._json(504, {"error": "curl timed out after %s seconds." % TIMEOUT})
            return

        time_ms = int((time.perf_counter() - t0) * 1000)
        status = None
        status_text = ""
        headers: dict[str, str] = {}
        content_type = ""
        if header_tmp_path and os.path.exists(header_tmp_path):
            try:
                raw_hdrs = Path(header_tmp_path).read_text(encoding="utf-8", errors="replace")
                status, status_text, headers, content_type = parse_dumped_headers(raw_hdrs)
            finally:
                try:
                    os.remove(header_tmp_path)
                except OSError:
                    pass

        self._json(
            200,
            {
                "exit_code": completed.returncode,
                "stdout": completed.stdout,
                "stderr": completed.stderr,
                "status": status,
                "status_text": status_text,
                "headers": headers,
                "content_type": content_type,
                "time_ms": time_ms,
            },
        )

    def _json(self, status: int, data: dict) -> None:
        raw = json.dumps(data).encode("utf-8")
        self._send(status, raw, "application/json; charset=utf-8")


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    url = "http://%s:%s" % (HOST, PORT)
    print("Open %s" % url)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        import webbrowser

        webbrowser.open(url)
    except Exception:
        pass
    try:
        thread.join()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
