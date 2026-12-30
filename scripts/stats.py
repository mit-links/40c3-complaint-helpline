#!/usr/bin/env python3
"""On-demand call statistics parser for EventPhone Complaint Helpline logs.

Reads /var/log/complaint-helpline/helpline.log (and rotated backups) or any
explicitly provided log file paths, printing privacy-safe call counts without
requiring any extra service, database, or runtime overhead.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
from typing import Sequence
from zoneinfo import ZoneInfo

DEFAULT_LOG_PATH = Path("/var/log/complaint-helpline/helpline.log")
DEFAULT_DISPLAY_TZ = "Europe/Berlin"
HISTOGRAM_MAX_WIDTH = 32
MIN_PROJECTION_SECONDS = 300

LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d{3}\s+\w+\s+complaint-helpline:\s+(?P<msg>.*)$"
)
TWO_PATH_CALL_RE = re.compile(
    r"^Call #(?P<seq>\d+) received(?: \((?P<via>via=hold)\))? -> playing path=(?P<path>\S+) clip=(?P<clip>\S+) \((?P<dur>\d+(?:\.\d+)?)s\)$"
)
LEGACY_CALL_RE = re.compile(
    r"^Call #(?P<seq>\d+) received -> playing (?P<clip>\S+) \((?P<dur>\d+(?:\.\d+)?)s\)$"
)
BUSY_RE = re.compile(
    r"^(?:Ignoring|Rejecting) concurrent incoming call \(busy(?:,\s*(?P<reason>[^)]+))?\)$"
)
HOLD_RE = re.compile(
    r"^Call #(?P<seq>\d+) received -> placed on hold \(queue=(?P<queue>\d+)\)$"
)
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
    """Return ordered, deduplicated log file paths (oldest rotated backup first)."""
    if paths:
        resolved: list[Path] = []
        seen: set[Path] = set()
        for path in paths:
            if not path.is_file():
                raise FileNotFoundError(f"Log file not found: {path}")
            canon = path.resolve()
            if canon not in seen:
                seen.add(canon)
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


def _resolve_tz(name: str | None = None):
    if name:
        return ZoneInfo(name)
    return datetime.now().astimezone().tzinfo


def _normalize_dt(dt: datetime, tz) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def parse_since(value: str, tz_name: str | None = None) -> datetime:
    """Parse an ISO date or datetime string.

    When tz_name is provided, returns a timezone-aware datetime in ZoneInfo(tz_name)
    (attaching tz_name if naive, or converting if an offset is present).
    When tz_name is None, normalizes aware values to host local naive datetime.
    """
    dt = datetime.fromisoformat(value.strip())
    if tz_name:
        return _normalize_dt(dt, ZoneInfo(tz_name))
    if dt.tzinfo is not None:
        return dt.astimezone(datetime.now().astimezone().tzinfo).replace(tzinfo=None)
    return dt


def _sorted_counts(counter: Counter[str]) -> dict[str, int]:
    return dict(sorted(counter.items(), key=lambda item: (-item[1], item[0])))


def build_last_24h_buckets(
    by_hour: dict[str, int], now: datetime | None = None
) -> list[tuple[str, int]]:
    """Return 24 chronological (YYYY-MM-DD HH:00, count) buckets ending at now."""
    end_hour = (now or datetime.now()).replace(minute=0, second=0, microsecond=0)
    buckets: list[tuple[str, int]] = []
    if end_hour.tzinfo is not None:
        end_utc = end_hour.astimezone(timezone.utc)
        for offset in range(23, -1, -1):
            hour_key = (
                (end_utc - timedelta(hours=offset))
                .astimezone(end_hour.tzinfo)
                .strftime("%Y-%m-%d %H:00")
            )
            buckets.append((hour_key, by_hour.get(hour_key, 0)))
    else:
        for offset in range(23, -1, -1):
            hour_key = (end_hour - timedelta(hours=offset)).strftime("%Y-%m-%d %H:00")
            buckets.append((hour_key, by_hour.get(hour_key, 0)))
    return buckets


def project_current_hour(
    count: int, now: datetime, since: datetime | None = None
) -> int | None:
    """Extrapolate the ongoing hour's call count to a full 60 minutes."""
    if count <= 0:
        return None
    hour_start = now.replace(minute=0, second=0, microsecond=0)
    eff_start = hour_start
    if since is not None:
        if now.tzinfo is not None:
            since_cmp = _normalize_dt(since, now.tzinfo)
        else:
            since_cmp = since.replace(tzinfo=None) if since.tzinfo is not None else since
        if since_cmp > now:
            return None
        if since_cmp > hour_start:
            eff_start = since_cmp
    elapsed = (now - eff_start).total_seconds()
    if elapsed < MIN_PROJECTION_SECONDS:
        return None
    return round(count * 3600.0 / elapsed)


def format_last_24h_histogram(
    buckets: Sequence[tuple[str, int]],
    max_width: int = HISTOGRAM_MAX_WIDTH,
    projected_last: int | None = None,
    tz_abbr: str | None = None,
) -> list[str]:
    """Render a pure-ASCII horizontal hourly histogram for the last 24 hours."""
    total_24h = sum(count for _, count in buckets)
    want_proj = (
        bool(buckets)
        and projected_last is not None
        and projected_last > buckets[-1][1]
    )
    max_candidates = [count for _, count in buckets]
    if want_proj and projected_last is not None:
        max_candidates.append(projected_last)
    max_val = max(max_candidates, default=0)

    ext_len = 0
    obs_lengths: list[int] = []
    for count in (c for _, c in buckets):
        if count == 0:
            obs_lengths.append(0)
        elif max_val <= max_width:
            obs_lengths.append(count)
        else:
            obs_lengths.append(max(1, round((count / max_val) * max_width)))

    show_proj = False
    if want_proj and projected_last is not None and obs_lengths:
        last_obs = obs_lengths[-1]
        if max_val <= max_width:
            proj_total_len = projected_last
        else:
            proj_total_len = max(last_obs, round((projected_last / max_val) * max_width))
        ext_len = max(0, proj_total_len - last_obs)
        show_proj = ext_len > 0

    unit = "call" if total_24h == 1 else "calls"
    tz_part = f", {tz_abbr}" if tz_abbr else ""
    header = f"Last 24h (hourly{tz_part}, {total_24h} {unit}"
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
        obs_len = obs_lengths[idx]
        if show_proj and projected_last is not None and idx == last_idx:
            bar = "#" * obs_len + ":" * ext_len + f" (~{projected_last})"
        else:
            bar = "#" * obs_len
        lines.append(f"  {label} {count:>4} | {bar}".rstrip())
    return lines


def parse_logs(
    paths: Sequence[Path],
    since: datetime | None = None,
    now: datetime | None = None,
    tz_name: str | None = None,
    log_tz_name: str | None = None,
) -> dict:
    """Parse one or more helpline log files and return aggregated statistics."""
    src_tz = _resolve_tz(log_tz_name)
    dst_tz = ZoneInfo(tz_name) if tz_name else src_tz
    ref_now = _normalize_dt(now, dst_tz) if now is not None else datetime.now(dst_tz)
    since_dt = _normalize_dt(since, dst_tz) if since is not None else None

    total_calls = 0
    busy_calls = 0
    busy_escalation = 0
    hold_queue_full = 0
    busy_other = 0
    held_calls = 0
    hold_immediate = 0
    hold_promoted = 0
    hold_abandoned = 0
    max_hold_queue = 0
    hold_wait_seconds: list[float] = []
    completed_calls = 0
    early_hangups = 0
    listen_durations: list[float] = []
    first_call: str | None = None
    last_call: str | None = None
    by_path: Counter[str] = Counter()
    by_clip: Counter[str] = Counter()
    clip_paths: dict[str, str] = {}
    by_day: Counter[str] = Counter()
    by_hour: Counter[str] = Counter()

    pending_call: dict | None = None
    tracked_held_seqs: set[int] = set()

    def _finalize_pending() -> None:
        nonlocal pending_call, completed_calls
        if pending_call is not None:
            if pending_call["included"] and pending_call["timer_finished"]:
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
                try:
                    ts_src = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S").replace(
                        tzinfo=src_tz
                    )
                except ValueError:
                    continue
                ts_dst = ts_src.astimezone(dst_tz)
                dst_str = ts_dst.strftime("%Y-%m-%d %H:%M:%S")
                in_window = since_dt is None or ts_dst >= since_dt

                msg = match.group("msg")

                if msg.startswith("Connected to baresip ctrl_tcp") or msg.startswith(
                    "Received signal "
                ):
                    _finalize_pending()
                    tracked_held_seqs.clear()
                    continue

                m_call = TWO_PATH_CALL_RE.match(msg)
                if m_call:
                    _finalize_pending()
                    seq = int(m_call.group("seq"))
                    call_path = m_call.group("path")
                    clip = m_call.group("clip")
                    expected_dur = float(m_call.group("dur"))
                    via_hold = m_call.group("via") == "via=hold"
                else:
                    m_legacy = LEGACY_CALL_RE.match(msg)
                    if m_legacy:
                        _finalize_pending()
                        seq = int(m_legacy.group("seq"))
                        call_path = "legacy"
                        clip = m_legacy.group("clip")
                        expected_dur = float(m_legacy.group("dur"))
                        via_hold = False
                    else:
                        seq = None
                        via_hold = False

                if seq is not None:
                    if in_window:
                        total_calls += 1
                        if via_hold:
                            hold_immediate += 1
                        by_path[call_path] += 1
                        by_clip[clip] += 1
                        clip_paths[clip] = call_path
                        by_day[dst_str[:10]] += 1
                        by_hour[f"{dst_str[:13]}:00"] += 1
                        if first_call is None or dst_str < first_call:
                            first_call = dst_str
                        if last_call is None or dst_str > last_call:
                            last_call = dst_str
                    pending_call = {
                        "seq": seq,
                        "expected_dur": expected_dur,
                        "timer_finished": False,
                        "included": in_window,
                    }
                    continue

                m_busy = BUSY_RE.match(msg)
                if m_busy:
                    if in_window:
                        busy_calls += 1
                        reason = m_busy.group("reason") or ""
                        if reason.startswith("escalation"):
                            busy_escalation += 1
                        elif reason == "hold-queue-full":
                            hold_queue_full += 1
                        else:
                            busy_other += 1
                    continue

                m_hold = HOLD_RE.match(msg)
                if m_hold:
                    seq = int(m_hold.group("seq"))
                    if in_window:
                        total_calls += 1
                        held_calls += 1
                        max_hold_queue = max(max_hold_queue, int(m_hold.group("queue")))
                        by_day[dst_str[:10]] += 1
                        by_hour[f"{dst_str[:13]}:00"] += 1
                        if first_call is None or dst_str < first_call:
                            first_call = dst_str
                        if last_call is None or dst_str > last_call:
                            last_call = dst_str
                        tracked_held_seqs.add(seq)
                    continue

                m_promoted = PROMOTED_RE.match(msg)
                if m_promoted:
                    _finalize_pending()
                    seq = int(m_promoted.group("seq"))
                    included = seq in tracked_held_seqs
                    tracked_held_seqs.discard(seq)
                    if included:
                        hold_promoted += 1
                        hold_wait_seconds.append(float(m_promoted.group("waited")))
                        by_path[m_promoted.group("path")] += 1
                        by_clip[m_promoted.group("clip")] += 1
                        clip_paths[m_promoted.group("clip")] = m_promoted.group("path")
                    pending_call = {
                        "seq": seq,
                        "expected_dur": float(m_promoted.group("dur")),
                        "timer_finished": False,
                        "included": included,
                    }
                    continue

                m_hold_left = HOLD_LEFT_RE.match(msg)
                if m_hold_left:
                    seq = int(m_hold_left.group("seq"))
                    if seq in tracked_held_seqs:
                        tracked_held_seqs.discard(seq)
                        hold_abandoned += 1
                        early_hangups += 1
                        hold_wait_seconds.append(float(m_hold_left.group("waited")))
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
                    if pending_call is not None and pending_call["seq"] == int(
                        m_end.group("seq")
                    ):
                        if pending_call["included"]:
                            listen_durations.append(elapsed)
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
    avg_hold_wait = (
        round(sum(hold_wait_seconds) / len(hold_wait_seconds), 2)
        if hold_wait_seconds
        else None
    )
    max_hold_wait = (
        round(max(hold_wait_seconds), 2) if hold_wait_seconds else None
    )
    hold_extension_calls = held_calls + hold_immediate + hold_queue_full
    simultaneous_events = held_calls + busy_calls
    if max_hold_queue > 0:
        peak_concurrent = 1 + max_hold_queue
    elif busy_calls > 0:
        peak_concurrent = 2
    elif total_calls > 0:
        peak_concurrent = 1
    else:
        peak_concurrent = 0

    last_24h_buckets = build_last_24h_buckets(dict(by_hour), now=ref_now)
    projected_current = project_current_hour(
        last_24h_buckets[-1][1], ref_now, since=since_dt
    )
    tz_label = tz_name or (ref_now.tzname() or "local")
    tz_abbr = ref_now.tzname() or tz_label

    return {
        "files_read": [str(p) for p in paths],
        "timezone": tz_label,
        "tz_abbr": tz_abbr,
        "total_calls": total_calls,
        "busy_calls": busy_calls,
        "busy_escalation": busy_escalation,
        "busy_other": busy_other,
        "held_calls": held_calls,
        "hold_immediate": hold_immediate,
        "hold_queue_full": hold_queue_full,
        "hold_extension_calls": hold_extension_calls,
        "hold_promoted": hold_promoted,
        "hold_abandoned": hold_abandoned,
        "simultaneous_events": simultaneous_events,
        "max_hold_queue": max_hold_queue,
        "peak_concurrent": peak_concurrent,
        "avg_hold_wait_seconds": avg_hold_wait,
        "max_hold_wait_seconds": max_hold_wait,
        "completed_calls": completed_calls,
        "early_hangups": early_hangups,
        "avg_listen_seconds": avg_listen,
        "first_call": first_call,
        "last_call": last_call,
        "by_path": _sorted_counts(by_path),
        "by_clip": _sorted_counts(by_clip),
        "clip_paths": dict(sorted(clip_paths.items())),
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
            lines.append(f"Busy calls: {busy}")
        return "\n".join(lines)

    total_detail = f"busy: {busy}"
    held = stats.get("held_calls", 0)
    hold_left = stats.get("hold_abandoned", 0)
    if held:
        total_detail += f", held: {held}"
    if hold_left:
        total_detail += f", left hold: {hold_left}"

    tz_label = stats.get("timezone")
    tz_abbr = stats.get("tz_abbr")
    if tz_label and tz_abbr and tz_label != tz_abbr:
        title = f"Complaint Helpline Stats ({tz_label} / {tz_abbr})"
    elif tz_label:
        title = f"Complaint Helpline Stats ({tz_label})"
    else:
        title = "Complaint Helpline Stats"
    period_suffix = f" ({tz_abbr})" if tz_abbr else ""

    lines = [
        title,
        "=" * len(title),
        f"Period:          {stats['first_call']} -> {stats['last_call']}{period_suffix}",
        f"Total calls:     {total} ({total_detail})",
        f"Completed:       {stats['completed_calls']} | Early hangups: {stats['early_hangups']}",
    ]

    avg = stats["avg_listen_seconds"]
    if avg is not None:
        lines.append(f"Avg listen time: {avg:.2f}s")

    hold_ext = stats.get("hold_extension_calls", 0)
    if busy > 0 or hold_ext > 0:
        lines.append("")
        lines.append("Concurrency & Hold (Pi-observed):")
        sim_parts: list[str] = []
        if held:
            sim_parts.append(f"held: {held}")
        busy_esc = stats.get("busy_escalation", 0)
        if busy_esc:
            sim_parts.append(f"escalated: {busy_esc}")
        hold_qf = stats.get("hold_queue_full", 0)
        if hold_qf:
            sim_parts.append(f"queue-full: {hold_qf}")
        busy_other = stats.get("busy_other", 0)
        if busy_other:
            sim_parts.append(f"other: {busy_other}")
        sim_total = stats.get("simultaneous_events", held + busy)
        if sim_parts:
            lines.append(f"  Simultaneous:    {sim_total} ({', '.join(sim_parts)})")
        else:
            lines.append(f"  Simultaneous:    {sim_total}")
        if hold_ext > 0:
            hold_imm = stats.get("hold_immediate", 0)
            hold_detail = f"held: {held}, immediate: {hold_imm}"
            if hold_qf:
                hold_detail += f", queue-full: {hold_qf}"
            lines.append(f"  Hold extension:  {hold_ext} ({hold_detail})")
            if held > 0:
                promoted = stats.get("hold_promoted", 0)
                outcomes = f"{promoted} promoted | {hold_left} left hold"
                avg_wait = stats.get("avg_hold_wait_seconds")
                max_wait = stats.get("max_hold_wait_seconds")
                if avg_wait is not None and max_wait is not None:
                    outcomes += f" | avg wait: {avg_wait:.2f}s (max {max_wait:.2f}s)"
                lines.append(f"  Hold outcomes:   {outcomes}")
        max_q = stats.get("max_hold_queue", 0)
        peak = stats.get("peak_concurrent", 0)
        if max_q > 0:
            lines.append(
                f"  Peak concurrent: {peak} (1 active + max hold queue {max_q})"
            )
        elif peak > 0:
            lines.append(f"  Peak concurrent: {peak} (busy call while active)")
        lines.append(
            "  Note: direct PBX busy-forwards to escalation are not visible to the Pi."
        )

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
    lines.extend(
        format_last_24h_histogram(
            buckets, projected_last=projected, tz_abbr=tz_abbr
        )
    )

    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Summarize call statistics from EventPhone Complaint Helpline logs."
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        help="Optional log file path(s). Defaults to /var/log/complaint-helpline/helpline.log*",
    )
    parser.add_argument(
        "--since",
        type=str,
        default=None,
        help="Only include calls starting on or after this ISO date/datetime (e.g. '2026-12-28 19:30').",
    )
    parser.add_argument(
        "--tz",
        default=DEFAULT_DISPLAY_TZ,
        help=f"IANA display timezone for stats, histogram, and --since (default: {DEFAULT_DISPLAY_TZ}).",
    )
    parser.add_argument(
        "--log-tz",
        default=None,
        help="IANA timezone of the log timestamps (default: host local timezone; pass 'UTC' when reading Pi logs on another host).",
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
        if args.tz:
            ZoneInfo(args.tz)
        if args.log_tz:
            ZoneInfo(args.log_tz)
        since_dt = parse_since(args.since, tz_name=args.tz) if args.since else None
        log_files = discover_log_files(args.paths)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    stats = parse_logs(
        log_files, since=since_dt, tz_name=args.tz, log_tz_name=args.log_tz
    )
    if args.as_json:
        print(json.dumps(stats, indent=2))
    else:
        print(format_stats(stats))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
