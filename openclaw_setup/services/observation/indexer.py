from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

_UTC = timezone.utc

# How many days of JSONL to include when generating context (today + yesterday)
_CONTEXT_LOOKBACK_DAYS = 2

from watchdog.events import FileSystemEventHandler, FileSystemEvent
from watchdog.observers import Observer

from ...shared.config import config
from ...shared.logger import log, log_error
from ...shared.types import ObservationRecord
from ...shared.utils import redact_secrets, safe_json_parse, write_text_file
from .vision import VisionFallback


_CACHE_FILE = "summaries_cache.json"


class ObservationIndexer:
    def __init__(
        self,
        vision_fallback: VisionFallback,
        raw_dir: str | None = None,
        context_dir: str | None = None,
    ) -> None:
        self._vision = vision_fallback
        self._raw_dir = raw_dir or config.observation_raw_dir
        self._context_dir = context_dir or config.context_dir

    async def run_once(self) -> None:
        records = await self._load_records()
        raw_dicts = [r.model_dump() for r in records]

        # Get LLM batch summary (single API call)
        batch_result = await self._get_batch_summary(raw_dicts)

        # Apply LLM summaries to records
        if batch_result:
            self._apply_event_summaries(records, batch_result.get("event_summaries", []))

        ctx = self._context_dir

        # Activity log — unified timeline with screenshots and summaries
        write_text_file(f"{ctx}/ACTIVITY_LOG.md", self._render_activity_log(records, batch_result))
        # Role & responsibilities — user profile files
        write_text_file(f"{ctx}/ROLE.md", self._render_role(records, batch_result))
        write_text_file(f"{ctx}/RESPONSIBILITIES.md", self._render_responsibilities(records, batch_result))

        log("observation-indexer", f"Indexed {len(records)} records → {ctx}")

    async def watch(self) -> None:
        await self.run_once()
        handler = _IndexerHandler(self)
        observer = Observer()
        observer.schedule(handler, self._raw_dir, recursive=False)
        observer.start()
        log("observation-indexer", f"Watching {self._raw_dir}")
        try:
            observer.join()
        except KeyboardInterrupt:
            observer.stop()
            observer.join()

    # ── Record loading ──

    async def _load_records(self) -> list[ObservationRecord]:
        raw_dir = Path(self._raw_dir)
        if not raw_dir.exists():
            return []

        cache = self._load_cache()

        # Prefer recent daily files (activitywatch-YYYY-MM-DD.jsonl)
        # Fall back to any .json/.jsonl if no daily files exist
        daily_files = self._get_recent_daily_files(raw_dir)
        if daily_files:
            files = daily_files
        else:
            files = [f for f in raw_dir.iterdir() if f.suffix in (".json", ".jsonl")]
        records: list[ObservationRecord] = []

        for file_path in files:
            raw = file_path.read_text(encoding="utf-8")
            if file_path.suffix == ".jsonl":
                parsed = [safe_json_parse(line, None) for line in raw.splitlines() if line.strip()]
            else:
                parsed_single = safe_json_parse(raw, None)
                parsed = parsed_single if isinstance(parsed_single, list) else ([parsed_single] if parsed_single else [])

            for value in parsed:
                if value is None:
                    continue
                try:
                    record = ObservationRecord.model_validate(value)
                except Exception:
                    continue

                cache_key = f"{record.timestamp}|{record.app_name}"

                # Check cache first for vision summaries
                if cache_key in cache:
                    record.summary_text = cache[cache_key]
                elif (
                    not record.summary_text
                    and not record.ocr_text
                    and record.screenshot_path
                    and Path(record.screenshot_path).exists()
                ):
                    try:
                        record.summary_text = await self._vision.describe_screenshot(record.screenshot_path)
                        if record.summary_text:
                            cache[cache_key] = record.summary_text
                            # Also cache by screenshot path for easy lookup in rendering
                            cache[f"ss|{record.screenshot_path}"] = record.summary_text
                    except Exception as error:
                        log_error("observation-indexer", f"Vision fallback failed for {record.screenshot_path}", error)

                record.summary_text = redact_secrets(record.summary_text) if record.summary_text else None
                record.ocr_text = redact_secrets(record.ocr_text) if record.ocr_text else None
                records.append(record)

        self._save_cache(cache)
        return sorted(records, key=lambda r: r.timestamp, reverse=True)

    def _get_recent_daily_files(self, raw_dir: Path) -> list[Path]:
        """Get daily JSONL files for the last _CONTEXT_LOOKBACK_DAYS days."""
        files: list[Path] = []
        today = datetime.now(_UTC).date()
        for i in range(_CONTEXT_LOOKBACK_DAYS):
            d = today - timedelta(days=i)
            fp = raw_dir / f"activitywatch-{d.isoformat()}.jsonl"
            if fp.exists():
                files.append(fp)
        return files

    # ── Batch LLM summary ──

    async def _get_batch_summary(self, raw_dicts: list[dict]) -> dict | None:
        if not raw_dicts:
            return None
        try:
            return await self._vision.summarize_activity(raw_dicts)
        except Exception as error:
            log_error("observation-indexer", "Batch summary failed", error)
            return None

    def _apply_event_summaries(
        self, records: list[ObservationRecord], event_summaries: list[dict]
    ) -> None:
        summary_map: dict[str, str] = {}
        for es in event_summaries:
            ts = es.get("timestamp", "")
            summary = es.get("summary", "")
            if ts and summary:
                summary_map[ts] = summary

        # Pass 1: exact timestamp match
        for record in records:
            if not record.summary_text and record.timestamp in summary_map:
                record.summary_text = redact_secrets(summary_map[record.timestamp])

        # Pass 2: propagate from same app
        app_summaries: dict[str, list[tuple[str, str]]] = {}
        for ts, summary in summary_map.items():
            for r in records:
                if r.timestamp == ts:
                    app_summaries.setdefault(r.app_name, []).append((ts, summary))
                    break

        for record in records:
            if not record.summary_text and record.app_name in app_summaries:
                candidates = app_summaries[record.app_name]
                closest = min(candidates, key=lambda x: abs(hash(x[0]) - hash(record.timestamp)))
                record.summary_text = redact_secrets(closest[1])

        # Pass 3: local fallback
        for record in records:
            if not record.summary_text:
                record.summary_text = self._local_summary(record)

    def _local_summary(self, record: ObservationRecord) -> str | None:
        if record.event_type == "afk-status":
            return record.window_title

        app = record.app_name
        title = record.window_title
        if not title:
            return None

        if app in ("Code", "Cursor", "Codex", "Zed"):
            parts = [p.strip() for p in title.replace("—", "-").split("-") if p.strip()]
            file_part = parts[0] if parts else title
            file_part = file_part.split("]")[-1].strip() if "]" in file_part else file_part
            project = parts[-1].strip() if len(parts) >= 2 else ""
            if project and project != file_part:
                return f"Editing {file_part} in {project}"
            return f"Editing {file_part}"

        if app in ("Google Chrome", "Firefox", "Safari", "Arc"):
            cleaned = title
            for suffix in [f"- {app}", f"– {app}", "– waleed-authornate"]:
                cleaned = cleaned.replace(suffix, "").strip()
            cleaned = cleaned.rstrip(" -–—").strip()
            if "Slack" in cleaned:
                return f"Using Slack: {cleaned.split('-')[0].strip()}"
            if "GitHub" in cleaned:
                return f"Browsing GitHub: {cleaned.split('-')[0].strip()}"
            if "ChatGPT" in cleaned:
                return f"Using ChatGPT: {cleaned.split('-')[0].strip()}"
            if "Linear" in cleaned:
                return f"Reviewing Linear: {cleaned.split('-')[0].strip()}"
            return f"Browsing: {cleaned}"

        if app in ("Terminal", "iTerm2", "Warp", "Alacritty"):
            return f"Working in terminal: {title}"

        return f"Using {app}: {title}"

    # ── Cache ──

    def _cache_path(self) -> Path:
        return Path(self._context_dir) / _CACHE_FILE

    def _load_cache(self) -> dict[str, str]:
        cp = self._cache_path()
        if not cp.exists():
            return {}
        try:
            return json.loads(cp.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_cache(self, cache: dict[str, str]) -> None:
        if len(cache) > 500:
            items = sorted(cache.items(), key=lambda x: x[0], reverse=True)[:500]
            cache = dict(items)
        write_text_file(str(self._cache_path()), json.dumps(cache, indent=2))

    # ── Single unified ACTIVITY_LOG.md ──

    def _render_activity_log(self, records: list[ObservationRecord], batch: dict | None) -> str:
        lines = ["# Activity Log", ""]
        lines.append(f"_Generated: {datetime.now(tz=_UTC).strftime('%Y-%m-%d %H:%M UTC')}_  ")
        lines.append(f"_Records: {len(records)}_")
        lines.append("")

        # ── Day Summary ──
        if batch and batch.get("day_summary"):
            lines.append("## Session Summary")
            lines.append("")
            lines.append(batch["day_summary"])
            lines.append("")

        # ── Active Projects ──
        if batch and batch.get("active_projects"):
            lines.append("## Active Projects")
            lines.append("")
            for proj in batch["active_projects"]:
                name = proj.get("name", "Unknown")
                desc = proj.get("description", "")
                count = proj.get("interaction_count", 0)
                lines.append(f"- **{name}** ({count} interactions) — {desc}")
            lines.append("")

        # ── Role Observations ──
        if batch and batch.get("role_observations"):
            lines.append("## Role Profile")
            lines.append("")
            for trait in batch["role_observations"]:
                lines.append(f"- {trait}")
            lines.append("")

        # ── Activity Timeline ──
        lines.append("## Activity Timeline")
        lines.append("")

        if not records:
            lines.append("No activity recorded yet.")
            return "\n".join(lines)

        # Group consecutive events by app
        cache = self._load_cache()
        groups = self._group_events(records)
        for group in groups:
            ts = group["start_time"]
            app = group["app_name"]
            titles = group.get("window_titles", [])
            ss = group.get("screenshot_path")
            count = group["count"]

            lines.append(f"### {ts}")
            lines.append("")
            lines.append(f"- **App:** {app}")
            # Show raw AW window titles
            if titles:
                if len(titles) == 1:
                    lines.append(f"- **Window:** {titles[0]}")
                else:
                    lines.append(f"- **Windows:** {', '.join(titles[:5])}")
            if count > 1:
                lines.append(f"- **Events:** {count}")
            if ss:
                lines.append(f"- **Screenshot:** `{ss}`")
                ss_desc = self._get_screenshot_description(ss, cache)
                if ss_desc:
                    lines.append(f"- **Screenshot Description:** {ss_desc}")
            lines.append("")

        return "\n".join(lines)

    def _get_screenshot_description(self, screenshot_path: str, cache: dict[str, str]) -> str | None:
        """Find the vision LLM description for a screenshot from cache."""
        # Direct path lookup
        return cache.get(f"ss|{screenshot_path}")

    def _render_role(self, records: list[ObservationRecord], batch: dict | None) -> str:
        lines = ["# ROLE", ""]

        # LLM-inferred role observations
        if batch and batch.get("role_observations"):
            lines.append("## About Me")
            lines.append("")
            for trait in batch["role_observations"]:
                lines.append(f"- {trait}")
            lines.append("")

        # App usage profile
        lines.append("## Application Profile")
        lines.append("")

        app_counts: dict[str, int] = {}
        for r in records[:100]:
            if r.app_name not in ("system", "UserNotificationCenter", "loginwindow"):
                app_counts[r.app_name] = app_counts.get(r.app_name, 0) + 1

        ranked_apps = sorted(app_counts.items(), key=lambda x: x[1], reverse=True)[:10]
        if ranked_apps:
            for app, count in ranked_apps:
                lines.append(f"- **{app}**: {count} events")
        else:
            lines.append("- No observation data yet.")

        return "\n".join(lines)

    def _render_responsibilities(self, records: list[ObservationRecord], batch: dict | None) -> str:
        lines = ["# RESPONSIBILITIES", ""]

        # LLM day summary as context
        if batch and batch.get("day_summary"):
            lines.append("## Current Focus")
            lines.append("")
            lines.append(batch["day_summary"])
            lines.append("")

        # Active projects as responsibilities
        if batch and batch.get("active_projects"):
            lines.append("## Active Work")
            lines.append("")
            for proj in batch["active_projects"]:
                name = proj.get("name", "Unknown")
                desc = proj.get("description", "")
                lines.append(f"- **{name}**: {desc}")
            lines.append("")

        # Deduplicated recent activities
        lines.append("## Recent Tasks")
        lines.append("")
        seen: set[str] = set()
        for r in records[:30]:
            text = r.summary_text or r.ocr_text or r.window_title or r.app_name
            normalized = text.strip().lower()[:80]
            if normalized not in seen:
                seen.add(normalized)
                lines.append(f"- {text}")
            if len(seen) >= 15:
                break

        if not seen:
            lines.append("- No inferred responsibilities yet.")

        return "\n".join(lines)

    def _group_events(self, records: list[ObservationRecord]) -> list[dict]:
        if not records:
            return []

        groups: list[dict] = []
        current_app = None
        current_group: dict | None = None

        for r in records:
            # Raw AW data for the Activity field — window title, not LLM summary
            raw_activity = r.window_title or r.event_type
            if r.app_name == current_app and current_group:
                current_group["count"] += 1
                # Collect unique window titles
                if raw_activity and raw_activity not in current_group["window_titles"]:
                    current_group["window_titles"].append(raw_activity)
                if r.screenshot_path and not current_group.get("screenshot_path"):
                    current_group["screenshot_path"] = r.screenshot_path
            else:
                current_group = {
                    "start_time": r.timestamp,
                    "app_name": r.app_name,
                    "window_titles": [raw_activity] if raw_activity else [],
                    "count": 1,
                    "screenshot_path": r.screenshot_path,
                }
                groups.append(current_group)
                current_app = r.app_name

        return groups


class _IndexerHandler(FileSystemEventHandler):
    def __init__(self, indexer: ObservationIndexer) -> None:
        self._indexer = indexer

    def on_created(self, event: FileSystemEvent) -> None:
        self._reindex()

    def on_modified(self, event: FileSystemEvent) -> None:
        self._reindex()

    def _reindex(self) -> None:
        import asyncio
        try:
            loop = asyncio.new_event_loop()
            loop.run_until_complete(self._indexer.run_once())
            loop.close()
        except Exception as error:
            log_error("observation-indexer", "Failed to re-index", error)
