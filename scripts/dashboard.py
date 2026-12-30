#!/usr/bin/env python3
"""Zero-dependency, localhost-only web dashboard for EventPhone Complaint Helpline stats.

Serves a self-contained HTML/SVG/JS dashboard bound strictly to 127.0.0.1 (intended
to be viewed privately via an SSH tunnel), or exports a standalone static HTML
snapshot with --output. Makes zero external network requests.
"""

from __future__ import annotations

import argparse
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import signal
import sys
import threading
from typing import Sequence
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import stats  # noqa: E402

BIND_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
DEFAULT_REFRESH_SECONDS = 15

SECURITY_HEADERS = (
    (
        "Content-Security-Policy",
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'",
    ),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Cache-Control", "no-store"),
)


def _safe_inline_json(data: object) -> str:
    """Serialize JSON safely for embedding inside an inline <script> block."""
    return (
        json.dumps(data, ensure_ascii=False)
        .replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def collect_stats(
    paths: Sequence[Path] | None = None,
    since: datetime | None = None,
    tz_name: str = stats.DEFAULT_DISPLAY_TZ,
    log_tz_name: str | None = None,
) -> dict:
    """Discover log files and compute aggregated helpline statistics."""
    log_files = stats.discover_log_files(paths)
    data = stats.parse_logs(
        log_files, since=since, tz_name=tz_name, log_tz_name=log_tz_name
    )
    now_dst = datetime.now(ZoneInfo(tz_name))
    data["generated_at"] = now_dst.strftime("%Y-%m-%d %H:%M:%S")
    return data


_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WH1NE — Complaint Helpline Dashboard</title>
<style>
  :root {
    --bg: #0b1120;
    --bg-accent: #111a2e;
    --card: rgba(17, 24, 39, 0.84);
    --card-border: rgba(148, 163, 184, 0.14);
    --card-hover: rgba(148, 163, 184, 0.28);
    --text: #e2e8f0;
    --text-strong: #f8fafc;
    --muted: #94a3b8;
    --dim: #64748b;
    --amber: #f59e0b;
    --emerald: #10b981;
    --sky: #38bdf8;
    --rose: #f43f5e;
    --violet: #a78bfa;
    --grid: rgba(148, 163, 184, 0.11);
    --sans: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
    --radius: 16px;
  }

  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; }
  body {
    min-height: 100vh;
    font-family: var(--sans);
    color: var(--text);
    background:
      radial-gradient(900px 420px at 8% -10%, rgba(56, 189, 248, 0.12), transparent 60%),
      radial-gradient(760px 380px at 92% -8%, rgba(245, 158, 11, 0.11), transparent 60%),
      linear-gradient(180deg, #0b1120 0%, #090e1a 100%);
    -webkit-font-smoothing: antialiased;
  }

  .wrap {
    max-width: 1240px;
    margin: 0 auto;
    padding: 24px 20px 44px;
  }

  /* Header */
  .topbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    margin-bottom: 22px;
  }

  .brand {
    display: flex;
    align-items: center;
    gap: 14px;
    min-width: 0;
  }

  .badge-whine {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 7px 13px;
    border-radius: 11px;
    background: linear-gradient(135deg, rgba(245, 158, 11, 0.24), rgba(244, 63, 94, 0.22));
    border: 1px solid rgba(245, 158, 11, 0.45);
    color: #fde68a;
    font-family: var(--mono);
    font-weight: 700;
    font-size: 14px;
    letter-spacing: 0.08em;
    white-space: nowrap;
  }

  .title-block h1 {
    margin: 0;
    font-size: 20px;
    font-weight: 700;
    color: var(--text-strong);
    letter-spacing: -0.01em;
  }

  .meta-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px 12px;
    margin-top: 4px;
    font-size: 12.5px;
    color: var(--muted);
  }

  .pill-status {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 2px 9px;
    border-radius: 999px;
    background: rgba(16, 185, 129, 0.14);
    border: 1px solid rgba(16, 185, 129, 0.35);
    color: #6ee7b7;
    font-weight: 600;
    font-size: 11.5px;
  }

  .pill-status.static {
    background: rgba(148, 163, 184, 0.14);
    border-color: rgba(148, 163, 184, 0.3);
    color: #cbd5e1;
  }

  .pill-status.error {
    background: rgba(244, 63, 94, 0.16);
    border-color: rgba(244, 63, 94, 0.4);
    color: #fda4af;
  }

  .dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: currentColor;
  }

  .pill-status.live .dot {
    box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.65);
    animation: pulse 2.2s infinite;
  }

  @keyframes pulse {
    0% { box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.55); }
    70% { box-shadow: 0 0 0 6px rgba(16, 185, 129, 0); }
    100% { box-shadow: 0 0 0 0 rgba(16, 185, 129, 0); }
  }

  .controls {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px;
  }

  .updated {
    font-family: var(--mono);
    font-size: 12px;
    color: var(--muted);
  }

  button.btn {
    appearance: none;
    cursor: pointer;
    font: 600 12.5px/1 var(--sans);
    color: var(--text-strong);
    background: rgba(30, 41, 59, 0.85);
    border: 1px solid var(--card-border);
    border-radius: 10px;
    padding: 8px 13px;
    transition: border-color 140ms ease, background 140ms ease, transform 80ms ease;
  }

  button.btn:hover {
    border-color: var(--card-hover);
    background: rgba(51, 65, 85, 0.85);
  }

  button.btn:active { transform: translateY(1px); }

  label.toggle {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    font-size: 12.5px;
    color: var(--muted);
    background: rgba(15, 23, 42, 0.7);
    border: 1px solid var(--card-border);
    border-radius: 10px;
    padding: 6px 11px;
    cursor: pointer;
    user-select: none;
  }

  label.toggle input {
    accent-color: var(--emerald);
    margin: 0;
  }

  .hidden { display: none !important; }

  /* Cards */
  .card {
    background: var(--card);
    border: 1px solid var(--card-border);
    border-radius: var(--radius);
    padding: 18px 20px;
    box-shadow: 0 12px 32px rgba(2, 6, 23, 0.32);
    backdrop-filter: blur(8px);
  }

  .card-head {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    justify-content: space-between;
    gap: 8px 14px;
    margin-bottom: 14px;
  }

  .card-title {
    margin: 0;
    font-size: 14px;
    font-weight: 600;
    color: var(--text-strong);
    letter-spacing: 0.01em;
  }

  .card-sub {
    font-size: 12px;
    color: var(--muted);
  }

  /* KPI Grid */
  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(5, minmax(0, 1fr));
    gap: 14px;
    margin-bottom: 16px;
  }

  .kpi {
    position: relative;
    overflow: hidden;
    padding: 16px 17px 15px;
  }

  .kpi::before {
    content: "";
    position: absolute;
    inset: 0 auto auto 0;
    width: 100%;
    height: 2px;
    background: var(--accent, var(--sky));
    opacity: 0.78;
  }

  .kpi-label {
    font-size: 11.5px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.07em;
    color: var(--muted);
  }

  .kpi-value {
    margin-top: 8px;
    font-size: 30px;
    font-weight: 700;
    line-height: 1.05;
    font-family: var(--mono);
    color: var(--text-strong);
    letter-spacing: -0.02em;
  }

  .kpi-sub {
    margin-top: 7px;
    font-size: 12px;
    color: var(--muted);
    line-height: 1.35;
  }

  /* Sections */
  .section-gap { margin-bottom: 16px; }

  .mid-grid {
    display: grid;
    grid-template-columns: minmax(0, 1.15fr) minmax(0, 0.85fr);
    gap: 16px;
    margin-bottom: 16px;
  }

  /* Legend */
  .legend-inline {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 14px;
    font-size: 12px;
    color: var(--muted);
  }

  .legend-item {
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }

  .swatch {
    width: 11px;
    height: 11px;
    border-radius: 3px;
    display: inline-block;
  }

  .swatch.proj {
    background: rgba(56, 189, 248, 0.18);
    border: 1.5px dashed rgba(56, 189, 248, 0.85);
  }

  /* SVG Containers */
  .chart-wrap {
    width: 100%;
    position: relative;
  }

  .chart-wrap svg {
    display: block;
    width: 100%;
    height: auto;
    overflow: visible;
  }

  .axis-label {
    fill: var(--dim);
    font-family: var(--mono);
    font-size: 11px;
  }

  .bar-hit {
    cursor: pointer;
    transition: opacity 120ms ease;
  }

  .bar-hit:hover .bar-main { filter: brightness(1.18); }

  /* Donut & Outcomes */
  .donut-layout {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 20px;
    margin-bottom: 16px;
  }

  .donut-box {
    width: 156px;
    height: 156px;
    flex: 0 0 156px;
  }

  .donut-legend {
    flex: 1 1 180px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }

  .path-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 9px 12px;
    border-radius: 10px;
    background: rgba(15, 23, 42, 0.55);
    border: 1px solid rgba(148, 163, 184, 0.1);
  }

  .path-name {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    font-size: 13px;
    font-weight: 600;
    color: var(--text-strong);
  }

  .path-metrics {
    font-family: var(--mono);
    font-size: 12.5px;
    color: var(--muted);
  }

  .path-metrics strong {
    color: var(--text-strong);
    font-weight: 700;
  }

  .outcome-block {
    padding-top: 14px;
    border-top: 1px solid var(--card-border);
  }

  .outcome-head {
    display: flex;
    justify-content: space-between;
    font-size: 12.5px;
    color: var(--muted);
    margin-bottom: 7px;
  }

  .seg-bar {
    height: 10px;
    border-radius: 999px;
    background: rgba(15, 23, 42, 0.8);
    overflow: hidden;
    display: flex;
  }

  .seg-complete { background: linear-gradient(90deg, #059669, #10b981); height: 100%; }
  .seg-early { background: linear-gradient(90deg, #e11d48, #f43f5e); height: 100%; }

  /* Concurrency block */
  .concurrency-block {
    margin-top: 16px;
    padding-top: 14px;
    border-top: 1px solid var(--card-border);
  }

  .kv-grid {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 9px;
    margin-top: 10px;
  }

  .kv-item {
    padding: 9px 11px;
    border-radius: 10px;
    background: rgba(15, 23, 42, 0.55);
    border: 1px solid rgba(148, 163, 184, 0.1);
  }

  .kv-k {
    font-size: 11px;
    color: var(--dim);
    text-transform: uppercase;
    letter-spacing: 0.05em;
  }

  .kv-v {
    margin-top: 3px;
    font-family: var(--mono);
    font-size: 14px;
    font-weight: 700;
    color: var(--text-strong);
  }

  .kv-detail {
    margin-top: 2px;
    font-size: 11.5px;
    color: var(--muted);
  }

  .caveat {
    margin: 10px 0 0;
    font-size: 11.5px;
    color: var(--dim);
    line-height: 1.4;
  }

  /* Clips */
  .clip-list {
    display: flex;
    flex-direction: column;
    gap: 9px;
  }

  .clip-row {
    display: grid;
    grid-template-columns: 78px minmax(170px, 240px) minmax(80px, 1fr) 86px;
    align-items: center;
    gap: 12px;
    padding: 8px 10px;
    border-radius: 10px;
    background: rgba(15, 23, 42, 0.44);
    border: 1px solid rgba(148, 163, 184, 0.08);
  }

  .clip-pill {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 3px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.02em;
    text-transform: lowercase;
  }

  .clip-pill.reject {
    background: rgba(245, 158, 11, 0.16);
    color: #fcd34d;
    border: 1px solid rgba(245, 158, 11, 0.35);
  }

  .clip-pill.voicemail {
    background: rgba(167, 139, 250, 0.16);
    color: #ddd6fe;
    border: 1px solid rgba(167, 139, 250, 0.35);
  }

  .clip-pill.legacy, .clip-pill.unknown {
    background: rgba(148, 163, 184, 0.14);
    color: #cbd5e1;
    border: 1px solid rgba(148, 163, 184, 0.28);
  }

  .clip-name {
    font-size: 13px;
    color: var(--text-strong);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .clip-track {
    height: 10px;
    border-radius: 999px;
    background: rgba(30, 41, 59, 0.8);
    overflow: hidden;
  }

  .clip-fill {
    height: 100%;
    border-radius: 999px;
  }

  .clip-fill.reject { background: linear-gradient(90deg, #d97706, #fbbf24); }
  .clip-fill.voicemail { background: linear-gradient(90deg, #7c3aed, #a78bfa); }
  .clip-fill.legacy, .clip-fill.unknown { background: linear-gradient(90deg, #475569, #94a3b8); }

  .clip-count {
    text-align: right;
    font-family: var(--mono);
    font-size: 12.5px;
    color: var(--muted);
    white-space: nowrap;
  }

  .clip-count strong { color: var(--text-strong); }

  /* Empty state */
  .empty {
    text-align: center;
    padding: 46px 20px;
    color: var(--muted);
  }

  .empty h2 {
    margin: 0 0 8px;
    color: var(--text-strong);
    font-size: 18px;
  }

  /* Tooltip */
  .tooltip {
    position: fixed;
    z-index: 50;
    pointer-events: none;
    background: rgba(2, 6, 23, 0.94);
    border: 1px solid rgba(148, 163, 184, 0.28);
    border-radius: 10px;
    padding: 8px 11px;
    font-size: 12px;
    color: var(--text-strong);
    box-shadow: 0 10px 26px rgba(0, 0, 0, 0.45);
    max-width: 240px;
    line-height: 1.4;
    transform: translate(-50%, -115%);
  }

  .tooltip .tt-title {
    font-family: var(--mono);
    font-size: 11.5px;
    color: var(--muted);
  }

  .tooltip .tt-val {
    font-family: var(--mono);
    font-weight: 700;
    font-size: 13px;
  }

  footer.foot {
    margin-top: 20px;
    text-align: center;
    font-size: 11.5px;
    color: var(--dim);
  }

  @media (max-width: 1024px) {
    .kpi-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .mid-grid { grid-template-columns: 1fr; }
  }

  @media (max-width: 680px) {
    .wrap { padding: 16px 14px 36px; }
    .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .kv-grid { grid-template-columns: 1fr; }
    .clip-row {
      grid-template-columns: 74px minmax(0, 1fr) 74px;
    }
    .clip-track { display: none; }
  }
</style>
</head>
<body>
<div class="wrap">
  <header class="topbar">
    <div class="brand">
      <div class="badge-whine">WH1NE</div>
      <div class="title-block">
        <h1>Complaint Helpline Dashboard</h1>
        <div class="meta-row">
          <span id="status-pill" class="pill-status"><span class="dot"></span><span id="status-text">Live</span></span>
          <span id="tz-badge"></span>
          <span id="period-badge"></span>
        </div>
      </div>
    </div>
    <div class="controls">
      <span id="updated-at" class="updated"></span>
      <button id="refresh-btn" class="btn hidden" type="button">Refresh</button>
      <label id="auto-toggle-wrap" class="toggle hidden">
        <input id="auto-toggle" type="checkbox" checked>
        <span id="auto-toggle-label">Auto 15s</span>
      </label>
    </div>
  </header>

  <main id="dashboard-root">
    <section id="empty-card" class="card empty hidden">
      <h2>No calls recorded yet</h2>
      <p id="empty-msg">Waiting for incoming calls in the inspected helpline log(s).</p>
    </section>

    <div id="content-root">
      <section id="kpi-grid" class="kpi-grid"></section>

      <section class="card section-gap">
        <div class="card-head">
          <div>
            <h2 class="card-title">Calls per Hour (Last 24h)</h2>
            <div id="hourly-sub" class="card-sub"></div>
          </div>
          <div class="legend-inline">
            <span class="legend-item"><span class="swatch" style="background:linear-gradient(180deg,#38bdf8,#0284c7)"></span>Recorded</span>
            <span id="proj-legend" class="legend-item hidden"><span class="swatch proj"></span>Projected current hour</span>
          </div>
        </div>
        <div id="hourly-chart" class="chart-wrap"></div>
      </section>

      <section class="mid-grid">
        <div class="card">
          <div class="card-head">
            <h2 class="card-title">Path Split &amp; Call Outcomes</h2>
            <span id="path-sub" class="card-sub"></span>
          </div>
          <div class="donut-layout">
            <div id="donut-chart" class="donut-box"></div>
            <div id="donut-legend" class="donut-legend"></div>
          </div>
          <div class="outcome-block">
            <div class="outcome-head">
              <span id="outcome-left"></span>
              <span id="outcome-right"></span>
            </div>
            <div class="seg-bar">
              <div id="seg-complete" class="seg-complete" style="width:0%"></div>
              <div id="seg-early" class="seg-early" style="width:0%"></div>
            </div>
          </div>
          <div id="concurrency-block" class="concurrency-block hidden">
            <div class="card-title" style="font-size:13px">Concurrency &amp; Hold (Pi-observed)</div>
            <div id="concurrency-grid" class="kv-grid"></div>
            <p class="caveat">Note: direct PBX busy-forwards to escalation are not visible to the Pi.</p>
          </div>
        </div>

        <div class="card">
          <div class="card-head">
            <div>
              <h2 class="card-title">Calls by Day</h2>
              <div id="daily-sub" class="card-sub"></div>
            </div>
          </div>
          <div id="daily-chart" class="chart-wrap"></div>
        </div>
      </section>

      <section class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Clip Breakdown</h2>
            <div id="clip-sub" class="card-sub"></div>
          </div>
        </div>
        <div id="clip-list" class="clip-list"></div>
      </section>
    </div>
  </main>

  <footer class="foot">
    Privacy-safe aggregate statistics only · Zero caller identifiers · Bound to localhost
  </footer>
</div>

<div id="tooltip" class="tooltip hidden"></div>

<script>
(() => {
  "use strict";

  const INITIAL_STATS = __INITIAL_STATS__;
  const CONFIG = __CONFIG__;
  const SVG_NS = "http://www.w3.org/2000/svg";

  const PATH_COLORS = {
    reject: "#f59e0b",
    voicemail: "#a78bfa",
    legacy: "#94a3b8",
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function svgEl(tag, attrs) {
    const node = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        node.setAttribute(k, String(v));
      }
    }
    return node;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function prettyClipName(filename) {
    const base = String(filename || "").replace(/\\.wav$/i, "").replace(/^\\d+-/, "");
    return base.replace(/[-_]+/g, " ").replace(/\\b\\w/g, (c) => c.toUpperCase()) || String(filename || "");
  }

  function formatPct(num, den) {
    if (!den || den <= 0) return "0.0%";
    return ((num / den) * 100).toFixed(1) + "%";
  }

  function showTooltip(evt, title, value, extra) {
    const tt = document.getElementById("tooltip");
    clear(tt);
    tt.appendChild(el("div", "tt-title", title));
    tt.appendChild(el("div", "tt-val", value));
    if (extra) tt.appendChild(el("div", "tt-title", extra));
    tt.classList.remove("hidden");
    const pad = 12;
    const x = Math.max(pad + 60, Math.min(window.innerWidth - pad - 60, evt.clientX));
    const y = Math.max(pad + 54, evt.clientY - 10);
    tt.style.left = x + "px";
    tt.style.top = y + "px";
  }

  function hideTooltip() {
    document.getElementById("tooltip").classList.add("hidden");
  }

  function renderKpis(data) {
    const grid = document.getElementById("kpi-grid");
    clear(grid);

    const total = data.total_calls || 0;
    const completed = data.completed_calls || 0;
    const early = data.early_hangups || 0;
    const finished = completed + early;
    const busy = data.busy_calls || 0;
    const held = data.held_calls || 0;
    const avgListen = data.avg_listen_seconds;
    const byPath = data.by_path || {};
    const rejectN = byPath.reject || 0;
    const vmN = byPath.voicemail || 0;
    const last24hEntries = Object.entries(data.last_24h || {});
    const total24h = last24hEntries.reduce((acc, [, v]) => acc + v, 0);
    const proj = data.current_hour_projected;
    const sim = data.simultaneous_events || 0;
    const holdExt = data.hold_extension_calls || 0;
    const peak = data.peak_concurrent || 0;

    const cards = [
      {
        label: "Total Calls",
        value: String(total),
        sub: `Busy: ${busy} · Held: ${held}`,
        accent: "#38bdf8",
      },
      {
        label: "Completion Rate",
        value: finished > 0 ? Math.round((completed / finished) * 100) + "%" : "—",
        sub: `${completed} completed · ${early} early`,
        accent: "#10b981",
      },
      {
        label: "Avg Listen Time",
        value: avgListen !== null && avgListen !== undefined ? avgListen.toFixed(1) + "s" : "—",
        sub: `Reject ${formatPct(rejectN, total)} · VM ${formatPct(vmN, total)}`,
        accent: "#f59e0b",
      },
      {
        label: "Last 24 Hours",
        value: String(total24h),
        sub: proj !== null && proj !== undefined ? `Current hour proj: ~${proj}/hr` : "Rolling 24h window",
        accent: "#a78bfa",
      },
      {
        label: "Peak Concurrent",
        value: String(peak),
        sub: `Simultaneous: ${sim} · Hold ext: ${holdExt}`,
        accent: "#f43f5e",
      },
    ];

    for (const c of cards) {
      const card = el("div", "card kpi");
      card.style.setProperty("--accent", c.accent);
      card.appendChild(el("div", "kpi-label", c.label));
      card.appendChild(el("div", "kpi-value", c.value));
      card.appendChild(el("div", "kpi-sub", c.sub));
      grid.appendChild(card);
    }
  }

  function niceMax(val) {
    if (val <= 4) return 4;
    const step = val <= 10 ? 2 : val <= 25 ? 5 : val <= 60 ? 10 : Math.ceil(val / 4 / 10) * 10;
    return Math.ceil(val / step) * step;
  }

  function renderHourlyChart(data) {
    const wrap = document.getElementById("hourly-chart");
    clear(wrap);
    const entries = Object.entries(data.last_24h || {});
    const total24h = entries.reduce((acc, [, v]) => acc + v, 0);
    const proj = data.current_hour_projected;
    const lastCount = entries.length ? entries[entries.length - 1][1] : 0;
    const showProj = entries.length > 0 && proj !== null && proj !== undefined && proj > lastCount;

    document.getElementById("hourly-sub").textContent =
      `${total24h} ${total24h === 1 ? "call" : "calls"} in the last 24 hours (${data.tz_abbr || data.timezone || "local"})`;
    document.getElementById("proj-legend").classList.toggle("hidden", !showProj);

    const W = 1120;
    const H = 260;
    const pad = { top: 20, right: 16, bottom: 38, left: 38 };
    const plotW = W - pad.left - pad.right;
    const plotH = H - pad.top - pad.bottom;

    const rawMax = Math.max(
      ...entries.map(([, v]) => v),
      showProj ? proj : 0,
      1
    );
    const yMax = niceMax(rawMax);
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Calls per hour chart" });

    const defs = svgEl("defs");
    const grad = svgEl("linearGradient", { id: "hr-grad", x1: "0", y1: "0", x2: "0", y2: "1" });
    grad.appendChild(svgEl("stop", { offset: "0%", "stop-color": "#38bdf8" }));
    grad.appendChild(svgEl("stop", { offset: "100%", "stop-color": "#0369a1" }));
    defs.appendChild(grad);
    svg.appendChild(defs);

    // Gridlines
    const ticks = 4;
    for (let i = 0; i <= ticks; i++) {
      const val = Math.round((yMax / ticks) * i);
      const y = pad.top + plotH - (val / yMax) * plotH;
      svg.appendChild(svgEl("line", {
        x1: pad.left, x2: W - pad.right, y1: y, y2: y,
        stroke: "rgba(148, 163, 184, 0.13)",
        "stroke-dasharray": i === 0 ? "none" : "3 4",
      }));
      const lbl = svgEl("text", {
        x: pad.left - 9, y: y + 4,
        "text-anchor": "end", class: "axis-label",
      });
      lbl.textContent = String(val);
      svg.appendChild(lbl);
    }

    const slotW = entries.length ? plotW / entries.length : plotW;
    const barW = Math.max(10, Math.min(30, slotW * 0.66));

    entries.forEach(([hourKey, count], idx) => {
      const cx = pad.left + slotW * idx + slotW / 2;
      const x = cx - barW / 2;
      const isLast = idx === entries.length - 1;
      const h = (count / yMax) * plotH;
      const y = pad.top + plotH - h;

      const g = svgEl("g", { class: "bar-hit" });
      // Invisible full-height hover target
      g.appendChild(svgEl("rect", {
        x: pad.left + slotW * idx, y: pad.top,
        width: slotW, height: plotH,
        fill: "transparent",
      }));

      if (isLast && showProj) {
        const projH = (proj / yMax) * plotH;
        const projY = pad.top + plotH - projH;
        g.appendChild(svgEl("rect", {
          x, y: projY, width: barW, height: Math.max(2, projH),
          rx: 5, fill: "rgba(56, 189, 248, 0.14)",
          stroke: "rgba(56, 189, 248, 0.85)",
          "stroke-width": 1.5,
          "stroke-dasharray": "4 3",
        }));
      }

      if (count > 0) {
        g.appendChild(svgEl("rect", {
          class: "bar-main",
          x, y, width: barW, height: Math.max(3, h),
          rx: 5, fill: "url(#hr-grad)",
        }));
      } else {
        g.appendChild(svgEl("rect", {
          x, y: pad.top + plotH - 2, width: barW, height: 2,
          rx: 1, fill: "rgba(148, 163, 184, 0.22)",
        }));
      }

      if (isLast && showProj) {
        const projY = pad.top + plotH - (proj / yMax) * plotH;
        const pt = svgEl("text", {
          x: cx, y: Math.max(12, projY - 6),
          "text-anchor": "middle",
          fill: "#7dd3fc",
          "font-family": "var(--mono)",
          "font-size": "10.5",
          "font-weight": "700",
        });
        pt.textContent = "~" + proj;
        g.appendChild(pt);
      }

      const extra = isLast && showProj
        ? `Projected full hour: ~${proj}`
        : isLast ? "Current hour (in progress)" : "";
      g.addEventListener("mousemove", (evt) => {
        showTooltip(evt, hourKey.slice(5) + " " + (data.tz_abbr || ""), `${count} ${count === 1 ? "call" : "calls"}`, extra);
      });
      g.addEventListener("mouseleave", hideTooltip);
      svg.appendChild(g);

      if (idx % 3 === 0 || isLast) {
        const tl = svgEl("text", {
          x: cx, y: H - 12,
          "text-anchor": "middle", class: "axis-label",
        });
        tl.textContent = hourKey.slice(11, 16);
        svg.appendChild(tl);
      }
    });

    wrap.appendChild(svg);
  }

  function renderPathAndOutcomes(data) {
    const donutWrap = document.getElementById("donut-chart");
    const legendWrap = document.getElementById("donut-legend");
    clear(donutWrap);
    clear(legendWrap);

    const total = data.total_calls || 0;
    const byPath = data.by_path || {};
    const pathEntries = Object.entries(byPath);
    const accounted = pathEntries.reduce((a, [, v]) => a + v, 0);
    const unpromoted = Math.max(0, total - accounted);
    document.getElementById("path-sub").textContent =
      unpromoted > 0 ? `${accounted} answered · ${unpromoted} currently held` : `${total} total calls`;

    const size = 156;
    const r = 56;
    const circ = 2 * Math.PI * r;
    const svg = svgEl("svg", { viewBox: `0 0 ${size} ${size}`, role: "img", "aria-label": "Path split donut chart" });
    svg.appendChild(svgEl("circle", {
      cx: size / 2, cy: size / 2, r,
      fill: "none", stroke: "rgba(30, 41, 59, 0.9)", "stroke-width": 20,
    }));

    let offset = 0;
    const segments = [...pathEntries];
    if (unpromoted > 0) segments.push(["held", unpromoted]);
    const denom = segments.reduce((a, [, v]) => a + v, 0) || 1;

    for (const [name, count] of segments) {
      const frac = count / denom;
      const len = frac * circ;
      const color = PATH_COLORS[name] || "#38bdf8";
      svg.appendChild(svgEl("circle", {
        cx: size / 2, cy: size / 2, r,
        fill: "none", stroke: color, "stroke-width": 20,
        "stroke-dasharray": `${len} ${circ - len}`,
        "stroke-dashoffset": String(-offset),
        transform: `rotate(-90 ${size / 2} ${size / 2})`,
      }));
      offset += len;

      const row = el("div", "path-row");
      const nameBox = el("span", "path-name");
      const sw = el("span", "swatch");
      sw.style.background = color;
      nameBox.appendChild(sw);
      nameBox.appendChild(document.createTextNode(name));
      const metrics = el("span", "path-metrics");
      metrics.appendChild(el("strong", "", String(count)));
      metrics.appendChild(document.createTextNode("  " + formatPct(count, denom)));
      row.appendChild(nameBox);
      row.appendChild(metrics);
      legendWrap.appendChild(row);
    }

    const centerVal = svgEl("text", {
      x: size / 2, y: size / 2 + 4,
      "text-anchor": "middle",
      fill: "#f8fafc",
      "font-family": "var(--mono)",
      "font-size": "24",
      "font-weight": "700",
    });
    centerVal.textContent = String(total);
    svg.appendChild(centerVal);

    const centerLbl = svgEl("text", {
      x: size / 2, y: size / 2 + 21,
      "text-anchor": "middle",
      fill: "#94a3b8",
      "font-size": "11",
    });
    centerLbl.textContent = "calls";
    svg.appendChild(centerLbl);
    donutWrap.appendChild(svg);

    // Outcomes bar
    const completed = data.completed_calls || 0;
    const early = data.early_hangups || 0;
    const fin = completed + early;
    document.getElementById("outcome-left").textContent =
      `Completed: ${completed} (${formatPct(completed, fin)})`;
    document.getElementById("outcome-right").textContent =
      `Early hangups: ${early} (${formatPct(early, fin)})`;
    document.getElementById("seg-complete").style.width = fin > 0 ? (completed / fin) * 100 + "%" : "0%";
    document.getElementById("seg-early").style.width = fin > 0 ? (early / fin) * 100 + "%" : "0%";

    // Concurrency & Hold
    const busy = data.busy_calls || 0;
    const holdExt = data.hold_extension_calls || 0;
    const cBlock = document.getElementById("concurrency-block");
    const cGrid = document.getElementById("concurrency-grid");
    clear(cGrid);

    if (busy > 0 || holdExt > 0) {
      cBlock.classList.remove("hidden");
      const held = data.held_calls || 0;
      const busyEsc = data.busy_escalation || 0;
      const holdQf = data.hold_queue_full || 0;
      const busyOther = data.busy_other || 0;
      const holdImm = data.hold_immediate || 0;
      const promoted = data.hold_promoted || 0;
      const holdLeft = data.hold_abandoned || 0;
      const avgWait = data.avg_hold_wait_seconds;
      const maxWait = data.max_hold_wait_seconds;
      const maxQ = data.max_hold_queue || 0;
      const peak = data.peak_concurrent || 0;

      const simParts = [];
      if (held) simParts.push(`held ${held}`);
      if (busyEsc) simParts.push(`escalated ${busyEsc}`);
      if (holdQf) simParts.push(`queue-full ${holdQf}`);
      if (busyOther) simParts.push(`other ${busyOther}`);

      const holdParts = [`held ${held}`, `immediate ${holdImm}`];
      if (holdQf) holdParts.push(`queue-full ${holdQf}`);

      const items = [
        { k: "Simultaneous", v: String(data.simultaneous_events || 0), d: simParts.join(" · ") || "none" },
        { k: "Hold Extension", v: String(holdExt), d: holdParts.join(" · ") },
        {
          k: "Hold Outcomes",
          v: `${promoted} / ${held}`,
          d: `${holdLeft} left hold` + (avgWait !== null && avgWait !== undefined ? ` · avg ${avgWait.toFixed(2)}s (max ${maxWait.toFixed(2)}s)` : ""),
        },
        {
          k: "Peak Concurrent",
          v: String(peak),
          d: maxQ > 0 ? `1 active + queue ${maxQ}` : "busy call while active",
        },
      ];

      for (const item of items) {
        const box = el("div", "kv-item");
        box.appendChild(el("div", "kv-k", item.k));
        box.appendChild(el("div", "kv-v", item.v));
        box.appendChild(el("div", "kv-detail", item.d));
        cGrid.appendChild(box);
      }
    } else {
      cBlock.classList.add("hidden");
    }
  }

  function renderDailyChart(data) {
    const wrap = document.getElementById("daily-chart");
    clear(wrap);
    const entries = Object.entries(data.by_day || {});
    document.getElementById("daily-sub").textContent =
      `${entries.length} active ${entries.length === 1 ? "day" : "days"}`;

    if (!entries.length) {
      wrap.appendChild(el("div", "card-sub", "No daily data yet."));
      return;
    }

    const W = 460;
    const H = 260;
    const pad = { top: 28, right: 16, bottom: 38, left: 36 };
    const plotW = W - pad.left - pad.right;
    const plotH = H - pad.top - pad.bottom;
    const yMax = niceMax(Math.max(...entries.map(([, v]) => v), 1));

    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Calls by day chart" });
    const defs = svgEl("defs");
    const grad = svgEl("linearGradient", { id: "day-grad", x1: "0", y1: "0", x2: "0", y2: "1" });
    grad.appendChild(svgEl("stop", { offset: "0%", "stop-color": "#10b981" }));
    grad.appendChild(svgEl("stop", { offset: "100%", "stop-color": "#047857" }));
    defs.appendChild(grad);
    svg.appendChild(defs);

    const ticks = 4;
    for (let i = 0; i <= ticks; i++) {
      const val = Math.round((yMax / ticks) * i);
      const y = pad.top + plotH - (val / yMax) * plotH;
      svg.appendChild(svgEl("line", {
        x1: pad.left, x2: W - pad.right, y1: y, y2: y,
        stroke: "rgba(148, 163, 184, 0.13)",
        "stroke-dasharray": i === 0 ? "none" : "3 4",
      }));
      const lbl = svgEl("text", {
        x: pad.left - 8, y: y + 4,
        "text-anchor": "end", class: "axis-label",
      });
      lbl.textContent = String(val);
      svg.appendChild(lbl);
    }

    const slotW = plotW / entries.length;
    const barW = Math.min(64, Math.max(20, slotW * 0.56));

    entries.forEach(([day, count], idx) => {
      const cx = pad.left + slotW * idx + slotW / 2;
      const x = cx - barW / 2;
      const h = (count / yMax) * plotH;
      const y = pad.top + plotH - h;

      const g = svgEl("g", { class: "bar-hit" });
      g.appendChild(svgEl("rect", {
        x: pad.left + slotW * idx, y: pad.top,
        width: slotW, height: plotH,
        fill: "transparent",
      }));
      g.appendChild(svgEl("rect", {
        class: "bar-main",
        x, y, width: barW, height: Math.max(3, h),
        rx: 7, fill: "url(#day-grad)",
      }));

      const valLbl = svgEl("text", {
        x: cx, y: Math.max(14, y - 7),
        "text-anchor": "middle",
        fill: "#e2e8f0",
        "font-family": "var(--mono)",
        "font-size": "12",
        "font-weight": "700",
      });
      valLbl.textContent = String(count);
      g.appendChild(valLbl);

      g.addEventListener("mousemove", (evt) => {
        showTooltip(evt, day, `${count} ${count === 1 ? "call" : "calls"}`, formatPct(count, data.total_calls || 0) + " of total");
      });
      g.addEventListener("mouseleave", hideTooltip);
      svg.appendChild(g);

      const dl = svgEl("text", {
        x: cx, y: H - 12,
        "text-anchor": "middle", class: "axis-label",
      });
      dl.textContent = day.slice(5);
      svg.appendChild(dl);
    });

    wrap.appendChild(svg);
  }

  function renderClips(data) {
    const list = document.getElementById("clip-list");
    clear(list);
    const entries = Object.entries(data.by_clip || {});
    const clipPaths = data.clip_paths || {};
    const totalPlays = entries.reduce((a, [, v]) => a + v, 0);
    const maxCount = Math.max(...entries.map(([, v]) => v), 1);

    document.getElementById("clip-sub").textContent =
      `${entries.length} unique clips · ${totalPlays} plays`;

    for (const [clipName, count] of entries) {
      const rawPath = clipPaths[clipName] || "unknown";
      const pillKind = rawPath === "reject" || rawPath === "voicemail" || rawPath === "legacy" ? rawPath : "unknown";

      const row = el("div", "clip-row");
      row.appendChild(el("span", `clip-pill ${pillKind}`, rawPath));

      const nameEl = el("span", "clip-name", prettyClipName(clipName));
      nameEl.title = clipName;
      row.appendChild(nameEl);

      const track = el("div", "clip-track");
      const fill = el("div", `clip-fill ${pillKind}`);
      fill.style.width = ((count / maxCount) * 100).toFixed(1) + "%";
      track.appendChild(fill);
      row.appendChild(track);

      const countEl = el("span", "clip-count");
      countEl.appendChild(el("strong", "", String(count)));
      countEl.appendChild(document.createTextNode("  " + formatPct(count, totalPlays)));
      row.appendChild(countEl);

      list.appendChild(row);
    }
  }

  function render(data) {
    const tz = data.timezone || "local";
    const abbr = data.tz_abbr || tz;
    document.getElementById("tz-badge").textContent = tz === abbr ? tz : `${tz} (${abbr})`;
    document.getElementById("period-badge").textContent =
      data.first_call && data.last_call ? `${data.first_call} → ${data.last_call}` : "No calls yet";
    document.getElementById("updated-at").textContent =
      data.generated_at ? `Updated ${data.generated_at}` : "";

    const total = data.total_calls || 0;
    document.getElementById("empty-card").classList.toggle("hidden", total > 0);
    document.getElementById("content-root").classList.toggle("hidden", total === 0);
    if (total === 0) {
      const busy = data.busy_calls || 0;
      document.getElementById("empty-msg").textContent =
        busy > 0 ? `No answered calls yet (busy events: ${busy}).` : "Waiting for incoming calls in the inspected helpline log(s).";
      return;
    }

    renderKpis(data);
    renderHourlyChart(data);
    renderPathAndOutcomes(data);
    renderDailyChart(data);
    renderClips(data);
  }

  // Live mode vs static snapshot mode
  const pill = document.getElementById("status-pill");
  const statusText = document.getElementById("status-text");
  const refreshBtn = document.getElementById("refresh-btn");
  const autoWrap = document.getElementById("auto-toggle-wrap");
  const autoToggle = document.getElementById("auto-toggle");
  const autoLabel = document.getElementById("auto-toggle-label");

  let timerId = null;

  async function refreshNow() {
    if (!CONFIG.liveEndpoint) return;
    try {
      const resp = await fetch(CONFIG.liveEndpoint, { cache: "no-store" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const next = await resp.json();
      pill.className = "pill-status live";
      statusText.textContent = "Live";
      render(next);
    } catch (err) {
      pill.className = "pill-status error";
      statusText.textContent = "Offline";
    }
  }

  function scheduleRefresh() {
    if (timerId !== null) {
      clearInterval(timerId);
      timerId = null;
    }
    if (CONFIG.liveEndpoint && CONFIG.refreshSeconds > 0 && autoToggle.checked) {
      timerId = setInterval(refreshNow, CONFIG.refreshSeconds * 1000);
    }
  }

  if (CONFIG.liveEndpoint) {
    pill.className = "pill-status live";
    statusText.textContent = "Live";
    refreshBtn.classList.remove("hidden");
    refreshBtn.addEventListener("click", refreshNow);
    if (CONFIG.refreshSeconds > 0) {
      autoWrap.classList.remove("hidden");
      autoLabel.textContent = `Auto ${CONFIG.refreshSeconds}s`;
      autoToggle.addEventListener("change", scheduleRefresh);
      scheduleRefresh();
    }
  } else {
    pill.className = "pill-status static";
    statusText.textContent = "Snapshot";
  }

  render(INITIAL_STATS);
})();
</script>
</body>
</html>
"""


def render_dashboard_html(
    initial_stats: dict,
    refresh_seconds: int = DEFAULT_REFRESH_SECONDS,
    live_endpoint: str | None = "/api/stats.json",
) -> str:
    """Render a self-contained HTML dashboard document with embedded stats JSON."""
    config = {
        "refreshSeconds": max(0, int(refresh_seconds)),
        "liveEndpoint": live_endpoint,
    }
    return _HTML_TEMPLATE.replace(
        "__INITIAL_STATS__", _safe_inline_json(initial_stats)
    ).replace("__CONFIG__", _safe_inline_json(config))


class DashboardServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        *,
        paths: Sequence[Path] | None,
        since: datetime | None,
        tz_name: str,
        log_tz_name: str | None,
        refresh_seconds: int,
        verbose: bool = False,
    ) -> None:
        self.paths = paths
        self.since = since
        self.tz_name = tz_name
        self.log_tz_name = log_tz_name
        self.refresh_seconds = refresh_seconds
        self.verbose = verbose
        super().__init__(server_address, handler_class)


class DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardServer

    def _send_security_headers(self) -> None:
        for key, value in SECURITY_HEADERS:
            self.send_header(key, value)

    def _send_bytes(
        self, status: HTTPStatus, content_type: str, body: bytes
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        route = urlsplit(self.path).path
        if route not in ("/", "/api/stats.json"):
            self._send_bytes(
                HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not Found\n"
            )
            return

        try:
            data = collect_stats(
                paths=self.server.paths,
                since=self.server.since,
                tz_name=self.server.tz_name,
                log_tz_name=self.server.log_tz_name,
            )
        except Exception as exc:
            msg = json.dumps({"error": str(exc)}).encode("utf-8")
            self._send_bytes(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "application/json; charset=utf-8",
                msg,
            )
            return

        if route == "/api/stats.json":
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._send_bytes(
                HTTPStatus.OK, "application/json; charset=utf-8", body
            )
        else:
            html = render_dashboard_html(
                data,
                refresh_seconds=self.server.refresh_seconds,
                live_endpoint="/api/stats.json",
            ).encode("utf-8")
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html)

    def log_message(self, format: str, *args: object) -> None:
        if self.server.verbose:
            super().log_message(format, *args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Serve a localhost-only web dashboard for EventPhone Complaint Helpline stats "
            "(or export a standalone static HTML file with --output)."
        )
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        help="Optional log file path(s). Defaults to /var/log/complaint-helpline/helpline.log*",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Localhost port on {BIND_HOST} (default: {DEFAULT_PORT}).",
    )
    parser.add_argument(
        "--since",
        type=str,
        default=None,
        help="Only include calls starting on or after this ISO date/datetime.",
    )
    parser.add_argument(
        "--tz",
        default=stats.DEFAULT_DISPLAY_TZ,
        help=f"IANA display timezone (default: {stats.DEFAULT_DISPLAY_TZ}).",
    )
    parser.add_argument(
        "--log-tz",
        default=None,
        help="IANA timezone of the log timestamps (default: host local timezone; pass 'UTC' when reading Pi logs on another host).",
    )
    parser.add_argument(
        "--refresh",
        type=int,
        default=DEFAULT_REFRESH_SECONDS,
        help=f"Auto-refresh interval in seconds; 0 disables (default: {DEFAULT_REFRESH_SECONDS}).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write a self-contained static HTML snapshot to this path and exit.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Log HTTP requests to stderr.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.tz:
            ZoneInfo(args.tz)
        if args.log_tz:
            ZoneInfo(args.log_tz)
        since_dt = stats.parse_since(args.since, tz_name=args.tz) if args.since else None
        initial = collect_stats(
            paths=args.paths,
            since=since_dt,
            tz_name=args.tz,
            log_tz_name=args.log_tz,
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.output is not None:
        html = render_dashboard_html(
            initial, refresh_seconds=0, live_endpoint=None
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(html, encoding="utf-8")
        print(f"Wrote static dashboard snapshot to {args.output}")
        return 0

    try:
        server = DashboardServer(
            (BIND_HOST, args.port),
            DashboardHandler,
            paths=args.paths,
            since=since_dt,
            tz_name=args.tz,
            log_tz_name=args.log_tz,
            refresh_seconds=args.refresh,
            verbose=args.verbose,
        )
    except OSError as exc:
        print(f"Error binding to {BIND_HOST}:{args.port}: {exc}", file=sys.stderr)
        return 1

    stopping = threading.Event()

    def _handle_signal(_signum: int, _frame: object) -> None:
        if stopping.is_set():
            return
        stopping.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            signal.signal(sig, _handle_signal)

    actual_port = server.server_address[1]
    print(
        f"Serving complaint helpline dashboard on http://{BIND_HOST}:{actual_port} "
        f"(Ctrl-C to stop)",
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
