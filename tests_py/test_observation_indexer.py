import json
import tempfile
from pathlib import Path

import pytest

from openclaw_setup.services.observation.indexer import ObservationIndexer


class FakeVision:
    async def describe_screenshot(self, path: str) -> str | None:
        return "Vision summary"

    async def summarize_activity(self, events: list[dict]) -> dict | None:
        return None


@pytest.mark.asyncio
async def test_turns_raw_observations_into_unified_activity_log():
    with tempfile.TemporaryDirectory() as root:
        raw_dir = Path(root) / "raw"
        context_dir = Path(root) / "context"
        raw_dir.mkdir()

        (raw_dir / "records.json").write_text(json.dumps([
            {
                "timestamp": "2026-03-19T10:00:00.000Z",
                "app_name": "Slack",
                "window_title": "Engineering - Slack",
                "url": "https://app.slack.com/client/T1/C1",
                "ocr_text": "Investigating onboarding bug",
                "event_type": "window-focus",
                "summary_text": "Investigating onboarding bug in Slack thread",
                "screenshot_path": None,
                "source": "readout",
            },
            {
                "timestamp": "2026-03-19T10:05:00.000Z",
                "app_name": "Cursor",
                "window_title": "scale-crx - modal.tsx",
                "url": None,
                "ocr_text": None,
                "event_type": "window-focus",
                "summary_text": "Editing onboarding modal copy",
                "screenshot_path": None,
                "source": "readout",
            },
        ]))

        indexer = ObservationIndexer(FakeVision(), str(raw_dir), str(context_dir))  # type: ignore[arg-type]
        await indexer.run_once()

        activity_log = (context_dir / "ACTIVITY_LOG.md").read_text()

        assert "Activity Log" in activity_log
        assert "Activity Timeline" in activity_log
        assert "Engineering - Slack" in activity_log  # raw window title
        assert "scale-crx - modal.tsx" in activity_log  # raw window title
        assert "Slack" in activity_log
        assert "Cursor" in activity_log
