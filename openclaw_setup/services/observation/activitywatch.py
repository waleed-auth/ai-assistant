"""Bridge between ActivityWatch and the observation indexer.

Polls the ActivityWatch REST API for recent window and AFK events,
transforms them into ObservationRecord-compatible JSONL, and writes
them to the raw observations directory so the existing indexer picks
them up automatically.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from ...shared.config import config
from ...shared.logger import log, log_error


_AW_BASE = "http://localhost:5600/api/0"
_OUTPUT_FILE = "activitywatch.jsonl"

# How far back to look on first run (minutes)
_INITIAL_LOOKBACK_MINUTES = 120

# Screenshots older than this are cleaned up
_MAX_SCREENSHOT_AGE_HOURS = 24


async def _capture_screenshot() -> str | None:
    """Capture the current screen using macOS screencapture. Returns path or None."""
    if not config.screenshot_enabled:
        return None
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ")
    screenshot_dir = Path(config.screenshot_dir)
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    path = screenshot_dir / f"screenshot_{ts}.png"
    proc = await asyncio.create_subprocess_exec(
        "screencapture", "-x", "-C", str(path),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()
    if proc.returncode == 0 and path.exists():
        return str(path)
    return None


def _cleanup_old_screenshots() -> None:
    """Delete screenshots older than _MAX_SCREENSHOT_AGE_HOURS."""
    sdir = Path(config.screenshot_dir)
    if not sdir.exists():
        return
    cutoff = datetime.now(timezone.utc) - timedelta(hours=_MAX_SCREENSHOT_AGE_HOURS)
    removed = 0
    for f in sdir.glob("screenshot_*.png"):
        try:
            mtime = datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc)
            if mtime < cutoff:
                f.unlink()
                removed += 1
        except Exception:
            pass
    if removed:
        log("activitywatch", f"Cleaned up {removed} old screenshot(s)")


def _aw_base_url() -> str:
    return config.activitywatch_url or _AW_BASE


def _poll_interval() -> int:
    return config.activitywatch_poll_seconds


async def _get_json(client: httpx.AsyncClient, url: str) -> list | dict | None:
    try:
        resp = await client.get(url, timeout=10)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        log_error("activitywatch", f"GET {url} failed", exc)
        return None


async def _resolve_buckets(client: httpx.AsyncClient) -> tuple[str | None, str | None]:
    """Find the aw-watcher-window and aw-watcher-afk bucket IDs."""
    buckets = await _get_json(client, f"{_aw_base_url()}/buckets/")
    if not buckets or not isinstance(buckets, dict):
        return None, None

    window_id: str | None = None
    afk_id: str | None = None
    for bid, meta in buckets.items():
        btype = meta.get("type", "")
        bclient = meta.get("client", "")
        if (btype in ("currentwindow", "aw-watcher-window") or bclient == "aw-watcher-window") and window_id is None:
            window_id = bid
        elif (btype in ("afkstatus", "aw-watcher-afk") or bclient == "aw-watcher-afk") and afk_id is None:
            afk_id = bid
    return window_id, afk_id


def _event_to_record(event: dict, source_bucket: str) -> dict | None:
    """Convert a single AW event into an ObservationRecord dict."""
    ts = event.get("timestamp")
    data = event.get("data", {})
    if not ts:
        return None

    app = data.get("app", "unknown")
    title = data.get("title", "")
    url = data.get("url")  # browser watcher includes this

    # AFK events have {"status": "not-afk"/"afk"}
    status = data.get("status")
    if status:
        app = "system"
        title = f"User is {status}"

    return {
        "timestamp": ts,
        "app_name": app,
        "window_title": title or None,
        "url": url,
        "ocr_text": None,
        "event_type": "window-focus" if not status else "afk-status",
        "summary_text": None,
        "screenshot_path": None,
        "source": "activitywatch",
    }


async def _fetch_events_since(
    client: httpx.AsyncClient,
    bucket_id: str,
    since: datetime,
) -> list[dict]:
    """Fetch recent events from a bucket, filtered to those after *since*."""
    url = f"{_aw_base_url()}/buckets/{bucket_id}/events?limit=200"
    data = await _get_json(client, url)
    if not isinstance(data, list):
        return []
    # Filter client-side — AW's start/end params can be unreliable.
    cutoff = since.isoformat()
    return [ev for ev in data if ev.get("timestamp", "") >= cutoff]


async def poll_loop() -> None:
    """Long-running loop: poll AW, write JSONL into raw observations dir."""
    raw_dir = Path(config.observation_raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    out_path = raw_dir / _OUTPUT_FILE

    last_check = datetime.now(timezone.utc) - timedelta(minutes=_INITIAL_LOOKBACK_MINUTES)

    log("activitywatch", f"Starting poller → {_aw_base_url()}, interval {_poll_interval()}s")

    async with httpx.AsyncClient() as client:
        while True:
            _cleanup_old_screenshots()

            window_bucket, afk_bucket = await _resolve_buckets(client)
            if not window_bucket:
                log("activitywatch", "No aw-watcher-window bucket found, retrying…")
                await asyncio.sleep(_poll_interval())
                continue

            all_events: list[dict] = []
            raw_events = await _fetch_events_since(client, window_bucket, last_check)
            for ev in raw_events:
                rec = _event_to_record(ev, window_bucket)
                if rec:
                    all_events.append(rec)

            if afk_bucket:
                afk_events = await _fetch_events_since(client, afk_bucket, last_check)
                for ev in afk_events:
                    rec = _event_to_record(ev, afk_bucket)
                    if rec:
                        all_events.append(rec)

            # Capture a screenshot and attach to the latest window event
            # that has a meaningful title (skip system/empty events)
            screenshot_path = await _capture_screenshot()
            if screenshot_path and all_events:
                latest_window = next(
                    (
                        e for e in reversed(all_events)
                        if e["event_type"] == "window-focus"
                        and e.get("window_title")
                        and e["app_name"] not in ("UserNotificationCenter", "loginwindow", "system")
                    ),
                    None,
                )
                if latest_window:
                    # Privacy: skip if foreground app is excluded
                    if latest_window["app_name"] in config.screenshot_exclude_apps:
                        Path(screenshot_path).unlink(missing_ok=True)
                    else:
                        latest_window["screenshot_path"] = screenshot_path
                        log("activitywatch", f"Screenshot attached: {latest_window['app_name']}")

            if all_events:
                # Sort chronologically and append to the file so history is preserved.
                all_events.sort(key=lambda r: r["timestamp"])
                new_lines = "\n".join(json.dumps(r) for r in all_events) + "\n"
                with open(out_path, "a", encoding="utf-8") as f:
                    f.write(new_lines)
                log("activitywatch", f"Appended {len(all_events)} records to {out_path.name}")

            last_check = datetime.now(timezone.utc)
            await asyncio.sleep(_poll_interval())
