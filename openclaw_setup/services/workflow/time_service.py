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
        """Find the screenshot closest to the queried activity.

        Args:
            query: Optional filter to match project/app/title.
            period: Time period to search within.
            target_time: Optional HH:MM in PKT to find the nearest screenshot to.

        Returns:
            Path to the screenshot file, or None.
        """
        start_dt, end_dt = _resolve_period(period)
        events = self._load_events(start_dt, end_dt)

        # Filter to events that have screenshots
        ss_events = [e for e in events if e.get("screenshot_path") and Path(e["screenshot_path"]).exists()]
        if not ss_events:
            return None

        # If there's a query, prefer screenshots from matching events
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

        # If a target time is given (e.g. "3pm" → "15:00"), find the closest
        if target_time:
            try:
                # Parse target as PKT time for today
                h, m = int(target_time.split(":")[0]), int(target_time.split(":")[1])
                today_pkt = datetime.now(_UTC).astimezone(_PKT).date()
                target_dt = datetime.combine(today_pkt, datetime.min.time().replace(hour=h, minute=m), tzinfo=_PKT).astimezone(_UTC)
                ss_events.sort(key=lambda e: abs((e["_parsed_ts"] - target_dt).total_seconds()))
            except Exception:
                pass

        # If sorted by target_time, first is closest. Otherwise, last is most recent.
        if target_time:
            return ss_events[0]["screenshot_path"] if ss_events else None
        return ss_events[-1]["screenshot_path"] if ss_events else None

    # ── Internal ──

    def _load_events(self, start: datetime, end: datetime) -> list[dict]:
        """Load raw AW events within the time range."""
        raw_dir = Path(self._raw_dir)
        if not raw_dir.exists():
            return []

        events: list[dict] = []
        for fp in raw_dir.iterdir():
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

    def _compute_durations(self, events: list[dict]) -> list[TimeEntry]:
        """Compute duration for each event based on gap to next event."""
        entries: list[TimeEntry] = []
        for i, ev in enumerate(events):
            app = ev.get("app_name", "unknown")
            if app in _NOISE_APPS:
                continue

            ts: datetime = ev["_parsed_ts"]
            title = ev.get("window_title") or ""

            # Duration = time until next event, capped at _MAX_GAP_SECONDS
            if i + 1 < len(events):
                next_ts: datetime = events[i + 1]["_parsed_ts"]
                gap = (next_ts - ts).total_seconds()
                duration = min(gap, _MAX_GAP_SECONDS)
            else:
                duration = 0  # last event, no duration info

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
