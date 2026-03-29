"""Time-tracking service that computes how long the user spent on apps/projects.

Reads raw ActivityWatch JSONL events and calculates durations by inferring
time-on-window from consecutive event timestamps. Supports filtering by
date range, app, and project (inferred from window titles).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, date, timedelta, timezone
from pathlib import Path

from ...shared.config import config
from ...shared.logger import log, log_error

_UTC = timezone.utc
_PKT = timezone(timedelta(hours=5))

# Max gap between consecutive events before we assume the user was idle (5 min)
_MAX_GAP_SECONDS = 300

# Default duration for the last event in a period (no next event to measure gap)
_DEFAULT_LAST_EVENT_SECONDS = 60

# Apps to exclude from time tracking (noise)
_NOISE_APPS = frozenset({
    "system", "UserNotificationCenter", "loginwindow",
    "SystemUIServer", "Spotlight",
})


@dataclass
class TimeEntry:
    """A single time span on one app/window."""
    timestamp: datetime
    app_name: str
    window_title: str
    project: str | None
    duration_seconds: float


@dataclass
class TimeBreakdown:
    """Aggregated time breakdown."""
    total_seconds: float = 0.0
    by_app: dict[str, float] = field(default_factory=dict)
    by_project: dict[str, float] = field(default_factory=dict)
    entries: list[TimeEntry] = field(default_factory=list)

    def format_total(self) -> str:
        return _fmt_duration(self.total_seconds)

    def format_by_app(self, limit: int = 10) -> list[dict]:
        ranked = sorted(self.by_app.items(), key=lambda x: x[1], reverse=True)[:limit]
        return [{"app": app, "duration": _fmt_duration(secs), "seconds": secs} for app, secs in ranked]

    def format_by_project(self, limit: int = 10) -> list[dict]:
        ranked = sorted(self.by_project.items(), key=lambda x: x[1], reverse=True)[:limit]
        return [{"project": proj, "duration": _fmt_duration(secs), "seconds": secs} for proj, secs in ranked]

    def to_summary_dict(self) -> dict:
        return {
            "total": self.format_total(),
            "total_seconds": self.total_seconds,
            "by_app": self.format_by_app(),
            "by_project": self.format_by_project(),
        }


@dataclass
class ActivityMatch:
    target_time: datetime | None
    matched_event: dict
    nearby_events: list[dict]
    screenshot_path: str | None
    distance_seconds: float


class TimeService:
    def __init__(self, raw_dir: str | None = None) -> None:
        self._raw_dir = raw_dir or config.observation_raw_dir

    def query_time(
        self,
        query: str | None = None,
        period: str = "today",
    ) -> TimeBreakdown:
        """Query time spent, optionally filtered by project/app name.

        Args:
            query: Optional filter — matches against project name, app name,
                   or window title (case-insensitive substring).
            period: One of "today", "yesterday", "this_week", "last_7_days",
                    or an ISO date like "2026-03-20".
        """
        start_dt, end_dt = _resolve_period(period)
        events = self._load_events(start_dt, end_dt)
        entries = self._compute_durations(events)

        if query:
            entries = self._filter_entries(entries, query)

        return self._aggregate(entries)

    def get_project_time(self, project: str, period: str = "today") -> TimeBreakdown:
        """Shortcut: get time for a specific project."""
        return self.query_time(query=project, period=period)

    def get_daily_summary(self, period: str = "today") -> TimeBreakdown:
        """Get full daily time breakdown."""
        return self.query_time(query=None, period=period)

    def find_nearest_screenshot(
        self,
        query: str | None = None,
        period: str = "today",
        target_time: str | None = None,
    ) -> str | None:
        """Find the screenshot attached to the matched activity, not just nearest file time."""
        match = self.find_activity_match(period=period, target_times=[target_time] if target_time else None, query=query)
        if match and match.screenshot_path and Path(match.screenshot_path).exists():
            return match.screenshot_path

        start_dt, end_dt = _resolve_period(period)
        return self._find_screenshot_from_events(start_dt, end_dt, query, target_time)

    def get_current_activity(self, *, max_age_seconds: int | None = None) -> ActivityMatch | None:
        """Return the most recent persisted activity, preferring screenshot snapshots."""
        lookback = max(max_age_seconds or 0, config.activitywatch_poll_seconds * 2, 900)
        end = datetime.now(_UTC)
        start = end - timedelta(seconds=lookback)
        events = self._load_events(start, end)
        candidates = [ev for ev in events if not _is_noise_event(ev)]
        if not candidates:
            return None

        candidates.sort(
            key=lambda ev: (
                ev.get("event_type") == "window-snapshot",
                bool(_event_screenshot_path(ev)),
                ev["_parsed_ts"],
            )
        )
        matched = candidates[-1]
        screenshot = _choose_screenshot_for_match(matched, list(reversed(candidates)))
        return ActivityMatch(
            target_time=None,
            matched_event=matched,
            nearby_events=candidates[-20:],
            screenshot_path=screenshot,
            distance_seconds=0.0,
        )

    def find_activity_match(
        self,
        *,
        period: str = "today",
        target_times: list[str] | None = None,
        query: str | None = None,
        window_minutes: int = 10,
    ) -> ActivityMatch | None:
        """Find the closest persisted activity for a specific time, keeping screenshot and text aligned."""
        if not target_times:
            return self.get_current_activity()

        best_match: ActivityMatch | None = None
        for target_time in target_times:
            target_dt = _resolve_target_datetime(period, target_time)
            if not target_dt:
                continue
            start_dt, end_dt = _resolve_period(period)
            search_start = max(start_dt, target_dt - timedelta(minutes=window_minutes))
            search_end = min(end_dt, target_dt + timedelta(minutes=window_minutes))
            events = self._load_events(search_start, search_end)
            candidates = [ev for ev in events if not _is_noise_event(ev)]
            if not candidates:
                continue

            filtered = [ev for ev in candidates if _event_matches_query(ev, query)] if query else candidates
            if not filtered:
                filtered = candidates

            matched = min(
                filtered,
                key=lambda ev: (
                    abs((ev["_parsed_ts"] - target_dt).total_seconds()),
                    0 if ev.get("event_type") == "window-snapshot" else 1,
                    0 if _event_screenshot_path(ev) else 1,
                ),
            )
            distance = abs((matched["_parsed_ts"] - target_dt).total_seconds())
            screenshot = _choose_screenshot_for_match(matched, filtered)
            match = ActivityMatch(
                target_time=target_dt,
                matched_event=matched,
                nearby_events=filtered,
                screenshot_path=screenshot,
                distance_seconds=distance,
            )

            if (
                best_match is None
                or match.distance_seconds < best_match.distance_seconds
                or (
                    match.distance_seconds == best_match.distance_seconds
                    and match.screenshot_path
                    and not best_match.screenshot_path
                )
            ):
                best_match = match

        return best_match

    def _find_screenshot_from_events(
        self, start: datetime, end: datetime, query: str | None, target_time: str | None,
    ) -> str | None:
        """Fallback: find screenshot via JSONL events."""
        events = self._load_events(start, end)
        ss_events = [e for e in events if e.get("screenshot_path") and Path(e["screenshot_path"]).exists()]
        if not ss_events:
            return None

        if query:
            q = query.lower()
            matching = [
                e for e in ss_events
                if q in (e.get("window_title") or "").lower()
                or q in (e.get("app_name") or "").lower()
                or q in (_infer_project(e.get("app_name", ""), e.get("window_title", "")) or "").lower()
            ]
            if matching:
                ss_events = matching

        if target_time:
            try:
                h, m = int(target_time.split(":")[0]), int(target_time.split(":")[1])
                today_pkt = datetime.now(_UTC).astimezone(_PKT).date()
                target_dt = datetime.combine(today_pkt, datetime.min.time().replace(hour=h, minute=m), tzinfo=_PKT).astimezone(_UTC)
                ss_events.sort(key=lambda e: abs((e["_parsed_ts"] - target_dt).total_seconds()))
                return ss_events[0]["screenshot_path"]
            except Exception:
                pass

        return ss_events[-1]["screenshot_path"] if ss_events else None

    # ── Internal ──

    def _load_events(self, start: datetime, end: datetime) -> list[dict]:
        """Load raw AW events within the time range."""
        raw_dir = Path(self._raw_dir)
        if not raw_dir.exists():
            return []

        # Prefer daily files that overlap the requested date range
        files = self._get_relevant_files(raw_dir, start, end)

        events: list[dict] = []
        for fp in files:
            if fp.suffix not in (".json", ".jsonl"):
                continue
            try:
                text = fp.read_text(encoding="utf-8")
                if fp.suffix == ".jsonl":
                    lines = [json.loads(line) for line in text.splitlines() if line.strip()]
                else:
                    parsed = json.loads(text)
                    lines = parsed if isinstance(parsed, list) else [parsed]

                for ev in lines:
                    ts_str = ev.get("timestamp", "")
                    if not ts_str:
                        continue
                    ts = _parse_ts(ts_str)
                    if ts and start <= ts <= end:
                        ev["_parsed_ts"] = ts
                        events.append(ev)
            except Exception:
                continue

        events.sort(key=lambda e: e["_parsed_ts"])
        return events

    def _get_relevant_files(self, raw_dir: Path, start: datetime, end: datetime) -> list[Path]:
        """Get files that might contain events in the [start, end] range.

        Prefers daily files (activitywatch-YYYY-MM-DD.jsonl) covering the range.
        Falls back to all files if no daily files exist.
        """
        # Collect daily files that overlap the date range
        daily_files: list[Path] = []
        d = start.date()
        while d <= end.date():
            fp = raw_dir / f"activitywatch-{d.isoformat()}.jsonl"
            if fp.exists():
                daily_files.append(fp)
            d += timedelta(days=1)

        if daily_files:
            # Also include legacy file if it exists (transition period)
            legacy = raw_dir / "activitywatch.jsonl"
            if legacy.exists():
                daily_files.append(legacy)
            return daily_files

        # No daily files — fall back to reading everything
        return [f for f in raw_dir.iterdir() if f.suffix in (".json", ".jsonl")]

    def _compute_durations(self, events: list[dict]) -> list[TimeEntry]:
        """Compute duration for each event based on gap to next event.

        Rules:
        - Duration = time until the next NON-DUPLICATE event, capped at _MAX_GAP_SECONDS
        - AFK events (noise apps) mark the end of a work span — don't count their time
        - Last event gets a small default duration (60s) so single-event periods aren't 0
        - Duplicate timestamps are deduplicated
        """
        # Deduplicate events with the same timestamp + app (polling overlap)
        seen: set[str] = set()
        deduped: list[dict] = []
        for ev in events:
            key = f"{ev.get('timestamp')}|{ev.get('app_name')}|{ev.get('window_title', '')}"
            if key not in seen:
                seen.add(key)
                deduped.append(ev)

        entries: list[TimeEntry] = []
        for i, ev in enumerate(deduped):
            app = ev.get("app_name", "unknown")
            if app in _NOISE_APPS:
                continue

            ts: datetime = ev["_parsed_ts"]
            title = ev.get("window_title") or ""

            # Find next event (skip noise to get accurate work duration)
            duration = _DEFAULT_LAST_EVENT_SECONDS
            for j in range(i + 1, len(deduped)):
                next_ts: datetime = deduped[j]["_parsed_ts"]
                gap = (next_ts - ts).total_seconds()
                if gap <= 0:
                    continue  # skip same-second events
                next_app = deduped[j].get("app_name", "")
                # If next event is AFK, cap the duration at the gap (user went idle)
                if next_app in _NOISE_APPS:
                    duration = min(gap, _MAX_GAP_SECONDS)
                else:
                    duration = min(gap, _MAX_GAP_SECONDS)
                break

            if duration <= 0:
                continue

            project = _infer_project(app, title)

            entries.append(TimeEntry(
                timestamp=ts,
                app_name=app,
                window_title=title,
                project=project,
                duration_seconds=duration,
            ))

        return entries

    def _filter_entries(self, entries: list[TimeEntry], query: str) -> list[TimeEntry]:
        """Filter entries matching query against project, app, or window title."""
        q = query.lower().strip()
        filtered = []
        for e in entries:
            if q in (e.project or "").lower():
                filtered.append(e)
            elif q in e.app_name.lower():
                filtered.append(e)
            elif q in e.window_title.lower():
                filtered.append(e)
        return filtered

    def _aggregate(self, entries: list[TimeEntry]) -> TimeBreakdown:
        breakdown = TimeBreakdown(entries=entries)
        for e in entries:
            breakdown.total_seconds += e.duration_seconds
            breakdown.by_app[e.app_name] = breakdown.by_app.get(e.app_name, 0) + e.duration_seconds
            if e.project:
                breakdown.by_project[e.project] = breakdown.by_project.get(e.project, 0) + e.duration_seconds
        return breakdown


# ── Helpers ──

def _fmt_duration(seconds: float) -> str:
    """Format seconds into human-readable string."""
    if seconds < 60:
        return f"{int(seconds)}s"
    minutes = seconds / 60
    if minutes < 60:
        return f"{int(minutes)}m"
    hours = int(minutes // 60)
    remaining_min = int(minutes % 60)
    if remaining_min == 0:
        return f"{hours}h"
    return f"{hours}h {remaining_min}m"


def _parse_ts(ts_str: str) -> datetime | None:
    """Parse an ISO timestamp string into a UTC datetime."""
    try:
        dt = datetime.fromisoformat(ts_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_UTC)
        return dt.astimezone(_UTC)
    except Exception:
        return None


def _resolve_period(period: str) -> tuple[datetime, datetime]:
    """Convert a period string to (start, end) UTC datetimes."""
    now = datetime.now(_UTC)

    if period == "today":
        # Today in PKT
        today_pkt = now.astimezone(_PKT).date()
        start = datetime.combine(today_pkt, datetime.min.time(), tzinfo=_PKT).astimezone(_UTC)
        end = start + timedelta(days=1)
    elif period == "yesterday":
        yesterday_pkt = (now.astimezone(_PKT) - timedelta(days=1)).date()
        start = datetime.combine(yesterday_pkt, datetime.min.time(), tzinfo=_PKT).astimezone(_UTC)
        end = start + timedelta(days=1)
    elif period == "this_week":
        today_pkt = now.astimezone(_PKT).date()
        monday = today_pkt - timedelta(days=today_pkt.weekday())
        start = datetime.combine(monday, datetime.min.time(), tzinfo=_PKT).astimezone(_UTC)
        end = now
    elif period == "last_7_days":
        start = now - timedelta(days=7)
        end = now
    else:
        # Try parsing as ISO date
        try:
            d = date.fromisoformat(period)
            start = datetime.combine(d, datetime.min.time(), tzinfo=_PKT).astimezone(_UTC)
            end = start + timedelta(days=1)
        except ValueError:
            # Default to today
            today_pkt = now.astimezone(_PKT).date()
            start = datetime.combine(today_pkt, datetime.min.time(), tzinfo=_PKT).astimezone(_UTC)
            end = start + timedelta(days=1)

    return start, end


def _parse_screenshot_time(filename: str) -> datetime | None:
    """Parse capture time from screenshot filename like 'screenshot_2026-03-29T08-39-52Z.png'."""
    try:
        # Extract: 2026-03-29T08-39-52Z
        ts_part = filename.replace("screenshot_", "").replace(".png", "")
        # Convert dashes in time portion back to colons: 2026-03-29T08:39:52Z
        # Format: YYYY-MM-DDTHH-MM-SSZ
        parts = ts_part.split("T")
        if len(parts) != 2:
            return None
        date_part = parts[0]  # 2026-03-29
        time_part = parts[1].replace("-", ":").rstrip("Z")  # 08:39:52
        iso = f"{date_part}T{time_part}+00:00"
        return datetime.fromisoformat(iso)
    except Exception:
        return None


def _infer_project(app: str, title: str) -> str | None:
    """Infer a project name from app + window title."""
    if not title:
        return None

    # VS Code / Cursor / editors: "filename — project-name"
    if app in ("Code", "Cursor", "Codex", "Zed"):
        parts = title.split("\u2014")  # em-dash
        if len(parts) >= 2:
            return parts[-1].strip()
        parts = title.split(" - ")
        if len(parts) >= 2:
            return parts[-1].strip()
        return None

    # Terminal: often has project dir in title
    if app in ("Terminal", "iTerm2", "Warp", "Alacritty"):
        # Look for common project directory patterns
        for pattern in [r"~/\S+/(\S+)", r"/([^/\s]+)\s*$"]:
            m = re.search(pattern, title)
            if m:
                return m.group(1)
        return None

    # Browser with Slack
    if "Slack" in title:
        return "Slack (communication)"

    # Browser with GitHub
    if "GitHub" in title:
        # Try to extract repo name from title
        m = re.search(r"(?:github\.com/\S+/)?(\S+)", title)
        return "GitHub"

    # Browser with Linear
    if "Linear" in title:
        return "Linear (project management)"

    return None


def _resolve_target_datetime(period: str, target_time: str) -> datetime | None:
    try:
        h, m = int(target_time.split(":")[0]), int(target_time.split(":")[1])
    except Exception:
        return None

    start, _ = _resolve_period(period)
    local_day = start.astimezone(_PKT).date()
    return datetime.combine(
        local_day,
        datetime.min.time().replace(hour=h, minute=m),
        tzinfo=_PKT,
    ).astimezone(_UTC)


def _event_matches_query(event: dict, query: str | None) -> bool:
    if not query:
        return True
    q = query.lower().strip()
    return (
        q in (event.get("window_title") or "").lower()
        or q in (event.get("app_name") or "").lower()
        or q in (_infer_project(event.get("app_name", ""), event.get("window_title", "")) or "").lower()
    )


def _event_screenshot_path(event: dict) -> str | None:
    path = event.get("screenshot_path")
    if path and Path(path).exists():
        return str(path)
    return None


def _choose_screenshot_for_match(matched_event: dict, events: list[dict]) -> str | None:
    direct = _event_screenshot_path(matched_event)
    if direct:
        return direct

    same_app = [
        ev for ev in events
        if ev.get("app_name") == matched_event.get("app_name") and _event_screenshot_path(ev)
    ]
    if same_app:
        same_app.sort(key=lambda ev: abs((ev["_parsed_ts"] - matched_event["_parsed_ts"]).total_seconds()))
        return _event_screenshot_path(same_app[0])

    with_screenshot = [ev for ev in events if _event_screenshot_path(ev)]
    if with_screenshot:
        with_screenshot.sort(key=lambda ev: abs((ev["_parsed_ts"] - matched_event["_parsed_ts"]).total_seconds()))
        return _event_screenshot_path(with_screenshot[0])

    return None


def _is_noise_event(event: dict) -> bool:
    return event.get("app_name") in _NOISE_APPS
