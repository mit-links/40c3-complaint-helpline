#!/usr/bin/env python3
"""On-demand call statistics parser for 40C3 Complaint Helpline logs.

Reads /var/log/complaint-helpline/helpline.log (and rotated backups) or any
explicitly provided log file paths, printing privacy-safe call counts without
requiring any extra service, database, or runtime overhead.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import sys
from typing import Sequence

DEFAULT_LOG_PATH = Path("/var/log/complaint-helpline/helpline.log")
HISTOGRAM_MAX_WIDTH = 32
MIN_PROJECTION_SECONDS = 300

LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d{3}\s+\w+\s+complaint-helpline:\s+(?P<msg>.*)$"
)
TWO_PATH_CALL_RE = re.compile(
    r"^Call #(?P<seq>\d+) received -> playing path=(?P<path>\S+) clip=(?P<clip>\S+) \((?P<dur>\d+(?:\.\d+)?)s\)$"
)
LEGACY_CALL_RE = re.compile(
    r"^Call #(?P<seq>\d+) received -> playing (?P<clip>\S+) \((?P<dur>\d+(?:\.\d+)?)s\)$"
)
BUSY_RE = re.compile(r"^(?:Ignoring|Rejecting) concurrent incoming call \(busy.*\)$")
HOLD_RE = re.compile(r"^Call #(?P<seq>\d+) received -> placed on hold \(queue=(?P<queue>\d+)\)$")
PROMOTED_RE = re.compile(
    r"^Call #(?P<seq>\d+) promoted from hold \(waited=(?P<waited>\d+(?:\.\d+)?)s\) -> playing path=(?P<path>\S+) clip=(?P<clip>\S+) \((?P<dur>\d+(?:\.\d+)?)s\)$"
)
HOLD_LEFT_RE = re.compile(
    r"^Call #(?P<seq>\d+) left hold queue \(waited=(?P<waited>\d+(?:\.\d+)?)s\)$"
)
TIMER_FINISHED_RE = re.compile(r"^Call #(?P<seq>\d+) clip finished; hanging up$")
CALL_ENDED_RE = re.compile(
    r"^Call #(?P<seq>\d+) ended \(clip=(?P<clip>\S+) elapsed=(?P<elapsed>\d+(?:\.\d+)?)s\)$"
)
ROTATED_SUFFIX_RE = re.compile(r"^(?P<base>.+)\.(?P<num>\d+)$")


def _sort_log_paths(paths: Sequence[Path]) -> list[Path]:
    """Sort rotated log files oldest-first (highest numeric suffix before active file)."""

    def _key(p: Path) -> tuple[str, int, str]:
        match = ROTATED_SUFFIX_RE.match(p.name)
        if match:
            return (str(p.parent / match.group("base")), -int(match.group("num")), p.name)
        return (str(p), 0, p.name)

    return sorted(paths, key=_key)


def discover_log_files(paths: Sequence[Path] | None = None) -> list[Path]:
    """Return ordered log file paths to inspect (oldest rotated backup first)."""
    if paths:
        resolved: list[Path] = []
        for path in paths:
            if not path.exists():
                raise FileNotFoundError(f"Log file not found: {path}")
            resolved.append(path)
        return _sort_log_paths(resolved)

    parent = DEFAULT_LOG_PATH.parent
    if not parent.is_dir():
        raise FileNotFoundError(f"Log directory not found: {parent}")

    base_name = DEFAULT_LOG_PATH.name
    found: list[Path] = []
    if DEFAULT_LOG_PATH.is_file():
        found.append(DEFAULT_LOG_PATH)

    backup_prefix = f"{base_name}."
    for entry in parent.iterdir():
        if not entry.is_file():
            continue
        if entry.name.startswith(backup_prefix):
            suffix = entry.name[len(backup_prefix) :]
            if suffix.isdigit():
                found.append(entry)

    if not found:
        raise FileNotFoundError(f"No log files found matching {DEFAULT_LOG_PATH}*")

    return _sort_log_paths(found)


def parse_since(value: str) -> datetime:
    """Parse an ISO date or datetime string (YYYY-MM-DD or YYYY-MM-DD HH:MM[:SS])."""
    return datetime.fromisoformat(value.strip())


def _sorted_counts(counter: Counter[str]) -> dict[str, int]:
    return dict(sorted(counter.items(), key=lambda item: (-item[1], item[0])))


def build_last_24h_buckets(
    by_hour: dict[str, int], now: datetime | None = None
) -> list[tuple[str, int]]:
    """Return 24 chronological (YYYY-MM-DD HH:00, count) buckets ending at now."""
    end_hour = (now or datetime.now()).replace(minute=0, second=0, microsecond=0)
    buckets: list[tuple[str, int]] = []
    for offset in range(23, -1, -1):
        hour_key = (end_hour - timedelta(hours=offset)).strftime("%Y-%m-%d %H:00")
        buckets.append((hour_key, by_hour.get(hour_key, 0)))
    return buckets


def project_current_hour(count: int, now: datetime) -> int | None:
    """Extrapolate the ongoing hour's call count to a full 60 minutes."""
    elapsed = now.minute * 60 + now.second
    if count <= 0 or elapsed < MIN_PROJECTION_SECONDS:
        return None
    return round(count * 3600.0 / elapsed)


def format_last_24h_histogram(
    buckets: Sequence[tuple[str, int]],
    max_width: int = HISTOGRAM_MAX_WIDTH,
    projected_last: int | None = None,
) -> list[str]:
    """Render a pure-ASCII horizontal hourly histogram for the last 24 hours."""
    total_24h = sum(count for _, count in buckets)
    show_proj = (
        bool(buckets)
        and projected_last is not None
        and projected_last > buckets[-1][1]
    )
    max_candidates = [count for _, count in buckets]
    if show_proj and projected_last is not None:
        max_candidates.append(projected_last)
    max_val = max(max_candidates, default=0)

    unit = "call" if total_24h == 1 else "calls"
    header = f"Last 24h (hourly, {total_24h} {unit}"
    if show_proj:
        header += "; : = projected"
    header += ")"
    if max_val > max_width:
        header += f" [scaled to {max_width} cols]"
    header += ":"

    lines = [header]
    last_idx = len(buckets) - 1
    for idx, (hour_key, count) in enumerate(buckets):
        label = hour_key[5:]
        if count == 0:
            obs_len = 0
        elif max_val <= max_width:
            obs_len = count
        else:
            obs_len = max(1, round((count / max_val) * max_width))

        if show_proj and projected_last is not None and idx == last_idx:
            if max_val <= max_width:
                proj_total_len = projected_last
            else:
                proj_total_len = max(obs_len, round((projected_last / max_val) * max_width))
            ext_len = max(0, proj_total_len - obs_len)
            bar = "#" * obs_len + ":" * ext_len + f" (~{projected_last})"
        else:
            bar = "#" * obs_len
        lines.append(f"  {label} {count:>4} | {bar}".rstrip())
    return lines


def parse_logs(
    paths: Sequence[Path],
    since: datetime | None = None,
    now: datetime | None = None,
) -> dict:
    """Parse one or more helpline log files and return aggregated statistics."""
    total_calls = 0
    busy_calls = 0
    held_calls = 0
    hold_abandoned = 0
    completed_calls = 0
    early_hangups = 0
    listen_durations: list[float] = []
    first_call: str | None = None
    last_call: str | None = None
    by_path: Counter[str] = Counter()
    by_clip: Counter[str] = Counter()
    by_day: Counter[str] = Counter()
    by_hour: Counter[str] = Counter()

    pending_call: dict | None = None

    def _finalize_pending() -> None:
        nonlocal pending_call, completed_calls
        if pending_call is not None:
            if pending_call["timer_finished"]:
                completed_calls += 1
            pending_call = None

    for path in paths:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.rstrip("\r\n")
                match = LINE_RE.match(line)
                if not match:
                    continue

                ts_str = match.group("ts")
                ts = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
                if since is not None and ts < since:
                    continue

                msg = match.group("msg")

                if msg.startswith("Connected to baresip ctrl_tcp") or msg.startswith(
                    "Received signal "
                ):
                    _finalize_pending()
                    continue

                m_call = TWO_PATH_CALL_RE.match(msg)
                if m_call:
                    _finalize_pending()
                    seq = int(m_call.group("seq"))
                    call_path = m_call.group("path")
                    clip = m_call.group("clip")
                    expected_dur = float(m_call.group("dur"))
                else:
                    m_legacy = LEGACY_CALL_RE.match(msg)
                    if m_legacy:
                        _finalize_pending()
                        seq = int(m_legacy.group("seq"))
                        call_path = "legacy"
                        clip = m_legacy.group("clip")
                        expected_dur = float(m_legacy.group("dur"))
                    else:
                        seq = None

                if seq is not None:
                    total_calls += 1
                    by_path[call_path] += 1
                    by_clip[clip] += 1
                    by_day[ts_str[:10]] += 1
                    by_hour[f"{ts_str[:13]}:00"] += 1
                    if first_call is None or ts_str < first_call:
                        first_call = ts_str
                    if last_call is None or ts_str > last_call:
                        last_call = ts_str
                    pending_call = {
                        "seq": seq,
                        "expected_dur": expected_dur,
                        "timer_finished": False,
                    }
                    continue

                if BUSY_RE.match(msg):
                    busy_calls += 1
                    continue

                m_hold = HOLD_RE.match(msg)
                if m_hold:
                    total_calls += 1
                    held_calls += 1
                    by_day[ts_str[:10]] += 1
                    by_hour[f"{ts_str[:13]}:00"] += 1
                    if first_call is None or ts_str < first_call:
                        first_call = ts_str
                    if last_call is None or ts_str > last_call:
                        last_call = ts_str
                    continue

                m_promoted = PROMOTED_RE.match(msg)
                if m_promoted:
                    _finalize_pending()
                    seq = int(m_promoted.group("seq"))
                    call_path = m_promoted.group("path")
                    clip = m_promoted.group("clip")
                    expected_dur = float(m_promoted.group("dur"))
                    by_path[call_path] += 1
                    by_clip[clip] += 1
                    pending_call = {
                        "seq": seq,
                        "expected_dur": expected_dur,
                        "timer_finished": False,
                    }
                    continue

                if HOLD_LEFT_RE.match(msg):
                    hold_abandoned += 1
                    early_hangups += 1
                    continue

                m_timer = TIMER_FINISHED_RE.match(msg)
                if m_timer:
                    if pending_call is not None and pending_call["seq"] == int(
                        m_timer.group("seq")
                    ):
                        pending_call["timer_finished"] = True
                    continue

                m_end = CALL_ENDED_RE.match(msg)
                if m_end:
                    elapsed = float(m_end.group("elapsed"))
                    listen_durations.append(elapsed)
                    if pending_call is not None and pending_call["seq"] == int(
                        m_end.group("seq")
                    ):
                        if (
                            pending_call["timer_finished"]
                            or elapsed >= pending_call["expected_dur"] - 1.0
                        ):
                            completed_calls += 1
                        else:
                            early_hangups += 1
                        pending_call = None

    _finalize_pending()

    avg_listen = (
        round(sum(listen_durations) / len(listen_durations), 2)
        if listen_durations
        else None
    )

    ref_now = now or datetime.now()
    last_24h_buckets = build_last_24h_buckets(dict(by_hour), now=ref_now)
    projected_current = project_current_hour(last_24h_buckets[-1][1], ref_now)

    return {
        "files_read": [str(p) for p in paths],
        "total_calls": total_calls,
        "busy_calls": busy_calls,
        "held_calls": held_calls,
        "hold_abandoned": hold_abandoned,
        "completed_calls": completed_calls,
        "early_hangups": early_hangups,
        "avg_listen_seconds": avg_listen,
        "first_call": first_call,
        "last_call": last_call,
        "by_path": _sorted_counts(by_path),
        "by_clip": _sorted_counts(by_clip),
        "by_day": dict(sorted(by_day.items())),
        "by_hour": dict(sorted(by_hour.items())),
        "last_24h": dict(last_24h_buckets),
        "current_hour_projected": projected_current,
    }


def format_stats(stats: dict, now: datetime | None = None) -> str:
    """Format aggregated call stats as a concise human-readable report."""
    total = stats["total_calls"]
    busy = stats["busy_calls"]

    if total == 0:
        lines = ["No calls found in the inspected log(s)."]
        if busy:
            lines.append(f"Busy calls ignored: {busy}")
        return "\n".join(lines)

    total_detail = f"busy ignored: {busy}"
    held = stats.get("held_calls", 0)
    hold_left = stats.get("hold_abandoned", 0)
    if held:
        total_detail += f", held: {held}"
    if hold_left:
        total_detail += f", left hold: {hold_left}"

    lines = [
        "40C3 Complaint Helpline Stats",
        "=============================",
        f"Period:          {stats['first_call']} -> {stats['last_call']}",
        f"Total calls:     {total} ({total_detail})",
        f"Completed:       {stats['completed_calls']} | Early hangups: {stats['early_hangups']}",
    ]

    avg = stats["avg_listen_seconds"]
    if avg is not None:
        lines.append(f"Avg listen time: {avg:.2f}s")

    lines.append("")
    lines.append("By path:")
    for path_name, count in stats["by_path"].items():
        pct = (count / total) * 100.0
        lines.append(f"  {path_name:<12} {count:>4} ({pct:5.1f}%)")

    lines.append("")
    lines.append("By clip:")
    for clip_name, count in stats["by_clip"].items():
        lines.append(f"  {clip_name:<30} {count:>4}")

    lines.append("")
    lines.append("By day:")
    for day, count in stats["by_day"].items():
        lines.append(f"  {day}  {count:>4}")

    lines.append("")
    if now is None and "last_24h" in stats:
        buckets = list(stats["last_24h"].items())
        projected = stats.get("current_hour_projected")
    else:
        ref_now = now or datetime.now()
        buckets = build_last_24h_buckets(stats["by_hour"], now=ref_now)
        projected = project_current_hour(buckets[-1][1], ref_now)
    lines.extend(format_last_24h_histogram(buckets, projected_last=projected))

    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Summarize call statistics from 40C3 Complaint Helpline logs."
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        help="Optional log file path(s). Defaults to /var/log/complaint-helpline/helpline.log*",
    )
    parser.add_argument(
        "--since",
        type=parse_since,
        default=None,
        help="Only include entries on or after this ISO date/datetime (e.g. '2026-12-28 19:30').",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output statistics as JSON.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        log_files = discover_log_files(args.paths)
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    stats = parse_logs(log_files, since=args.since)
    if args.as_json:
        print(json.dumps(stats, indent=2))
    else:
        print(format_stats(stats))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
