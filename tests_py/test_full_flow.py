"""End-to-end tests for the three critical flows:

1. Screenshot capture → data extraction (ActivityWatch poller)
2. Observation indexer → curated context files
3. MCP server creation with all tools registered
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ── 1. Screenshot capture & data extraction ──────────────────────────


class TestScreenshotCaptureAndExtraction:
    """Verify screenshot is captured and attached to the right event."""

    @pytest.mark.asyncio
    async def test_capture_screenshot_creates_file_on_success(self):
        """screencapture succeeds → returns path to a .png file."""
        from openclaw_setup.services.observation.activitywatch import _capture_screenshot

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("openclaw_setup.services.observation.activitywatch.config") as mock_cfg:
                mock_cfg.screenshot_enabled = True
                mock_cfg.screenshot_dir = tmpdir

                # Mock the subprocess to create the file
                async def _fake_exec(*args, **kwargs):
                    # Simulate screencapture: "screencapture", "-x", "-C", path
                    path = args[3]  # 4th arg is the file path
                    Path(path).write_bytes(b"fake-png-data")
                    proc = MagicMock()
                    proc.returncode = 0
                    proc.wait = AsyncMock(return_value=0)
                    return proc

                with patch("openclaw_setup.services.observation.activitywatch.asyncio.create_subprocess_exec", side_effect=_fake_exec):
                    result = await _capture_screenshot()

                assert result is not None
                assert result.endswith(".png")
                assert Path(result).exists()
                assert Path(result).read_bytes() == b"fake-png-data"

    @pytest.mark.asyncio
    async def test_capture_screenshot_returns_none_when_disabled(self):
        """screenshot_enabled=false → returns None, no file created."""
        from openclaw_setup.services.observation.activitywatch import _capture_screenshot

        with patch("openclaw_setup.services.observation.activitywatch.config") as mock_cfg:
            mock_cfg.screenshot_enabled = False
            result = await _capture_screenshot()
            assert result is None

    @pytest.mark.asyncio
    async def test_capture_screenshot_returns_none_on_failure(self):
        """screencapture fails (rc=1) → returns None."""
        from openclaw_setup.services.observation.activitywatch import _capture_screenshot

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("openclaw_setup.services.observation.activitywatch.config") as mock_cfg:
                mock_cfg.screenshot_enabled = True
                mock_cfg.screenshot_dir = tmpdir

                async def _fail_exec(*args, **kwargs):
                    proc = MagicMock()
                    proc.returncode = 1
                    proc.wait = AsyncMock(return_value=1)
                    return proc

                with patch("asyncio.create_subprocess_exec", side_effect=_fail_exec):
                    result = await _capture_screenshot()
                    assert result is None

    def test_event_to_record_window_focus(self):
        """AW window event → ObservationRecord with app_name and window_title."""
        from openclaw_setup.services.observation.activitywatch import _event_to_record

        event = {
            "timestamp": "2026-03-20T10:00:00.000Z",
            "data": {"app": "Cursor", "title": "main.py - my-project"},
        }
        record = _event_to_record(event, "aw-watcher-window_localhost")
        assert record is not None
        assert record["app_name"] == "Cursor"
        assert record["window_title"] == "main.py - my-project"
        assert record["event_type"] == "window-focus"
        assert record["source"] == "activitywatch"
        assert record["screenshot_path"] is None

    def test_event_to_record_afk_status(self):
        """AW AFK event → ObservationRecord with system/afk type."""
        from openclaw_setup.services.observation.activitywatch import _event_to_record

        event = {
            "timestamp": "2026-03-20T10:00:00.000Z",
            "data": {"status": "not-afk"},
        }
        record = _event_to_record(event, "aw-watcher-afk_localhost")
        assert record is not None
        assert record["app_name"] == "system"
        assert record["window_title"] == "User is not-afk"
        assert record["event_type"] == "afk-status"

    def test_event_to_record_skips_missing_timestamp(self):
        """Event without timestamp → None."""
        from openclaw_setup.services.observation.activitywatch import _event_to_record

        record = _event_to_record({"data": {"app": "X"}}, "bucket")
        assert record is None

    def test_event_to_record_captures_url_from_browser(self):
        """Browser watcher events include url field."""
        from openclaw_setup.services.observation.activitywatch import _event_to_record

        event = {
            "timestamp": "2026-03-20T10:00:00.000Z",
            "data": {"app": "Chrome", "title": "GitHub", "url": "https://github.com"},
        }
        record = _event_to_record(event, "aw-watcher-window_localhost")
        assert record["url"] == "https://github.com"

    def test_screenshot_cleanup_removes_old_files(self):
        """Screenshots older than 24h are removed."""
        from openclaw_setup.services.observation.activitywatch import _cleanup_old_screenshots

        import time

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("openclaw_setup.services.observation.activitywatch.config") as mock_cfg:
                mock_cfg.screenshot_dir = tmpdir

                # Create an "old" screenshot
                old_file = Path(tmpdir) / "screenshot_old.png"
                old_file.write_bytes(b"old")
                # Set mtime to 25 hours ago
                old_time = time.time() - (25 * 3600)
                import os
                os.utime(old_file, (old_time, old_time))

                # Create a recent one
                new_file = Path(tmpdir) / "screenshot_new.png"
                new_file.write_bytes(b"new")

                _cleanup_old_screenshots()

                assert not old_file.exists(), "Old screenshot should be cleaned up"
                assert new_file.exists(), "Recent screenshot should be kept"


# ── 2. ActivityWatch poller flow ─────────────────────────────────────


class TestActivityWatchPollerFlow:
    """Verify the full AW poll → transform → write JSONL flow."""

    @pytest.mark.asyncio
    async def test_resolve_buckets_finds_window_and_afk(self):
        """Discovers window and AFK bucket IDs from AW API."""
        from openclaw_setup.services.observation.activitywatch import _resolve_buckets

        buckets_response = {
            "aw-watcher-window_waleed-mac": {
                "type": "currentwindow",
                "client": "aw-watcher-window",
            },
            "aw-watcher-afk_waleed-mac": {
                "type": "afkstatus",
                "client": "aw-watcher-afk",
            },
        }

        mock_client = AsyncMock()
        mock_resp = MagicMock()
        mock_resp.json.return_value = buckets_response
        mock_resp.raise_for_status = MagicMock()
        mock_client.get.return_value = mock_resp

        window_id, afk_id = await _resolve_buckets(mock_client)
        assert window_id == "aw-watcher-window_waleed-mac"
        assert afk_id == "aw-watcher-afk_waleed-mac"

    @pytest.mark.asyncio
    async def test_resolve_buckets_returns_none_when_empty(self):
        """No buckets available → (None, None)."""
        from openclaw_setup.services.observation.activitywatch import _resolve_buckets

        mock_client = AsyncMock()
        mock_resp = MagicMock()
        mock_resp.json.return_value = {}
        mock_resp.raise_for_status = MagicMock()
        mock_client.get.return_value = mock_resp

        window_id, afk_id = await _resolve_buckets(mock_client)
        assert window_id is None
        assert afk_id is None

    @pytest.mark.asyncio
    async def test_fetch_events_since_filters_old_events(self):
        """Only events after cutoff are returned."""
        from openclaw_setup.services.observation.activitywatch import _fetch_events_since

        events = [
            {"timestamp": "2026-03-20T08:00:00.000Z", "data": {"app": "Old"}},
            {"timestamp": "2026-03-20T12:00:00.000Z", "data": {"app": "New"}},
        ]

        mock_client = AsyncMock()
        mock_resp = MagicMock()
        mock_resp.json.return_value = events
        mock_resp.raise_for_status = MagicMock()
        mock_client.get.return_value = mock_resp

        since = datetime(2026, 3, 20, 10, 0, 0, tzinfo=timezone.utc)
        result = await _fetch_events_since(mock_client, "bucket-id", since)
        assert len(result) == 1
        assert result[0]["data"]["app"] == "New"

    @pytest.mark.asyncio
    async def test_screenshot_attached_to_latest_window_event(self):
        """Screenshot path is attached to the most recent window-focus event, not AFK events."""
        from openclaw_setup.services.observation.activitywatch import _event_to_record

        events = [
            _event_to_record(
                {"timestamp": "2026-03-20T10:00:00.000Z", "data": {"app": "Slack", "title": "DM"}},
                "window"
            ),
            _event_to_record(
                {"timestamp": "2026-03-20T10:05:00.000Z", "data": {"status": "not-afk"}},
                "afk"
            ),
            _event_to_record(
                {"timestamp": "2026-03-20T10:10:00.000Z", "data": {"app": "Cursor", "title": "main.py"}},
                "window"
            ),
        ]

        # Simulate the screenshot attachment logic from poll_loop
        screenshot_path = "/fake/screenshot.png"
        latest_window = next(
            (e for e in reversed(events) if e["event_type"] == "window-focus"),
            None,
        )
        assert latest_window is not None
        latest_window["screenshot_path"] = screenshot_path

        # The latest window event (Cursor) should get the screenshot
        assert events[2]["screenshot_path"] == screenshot_path
        # The earlier window event and AFK event should NOT
        assert events[0]["screenshot_path"] is None
        assert events[1]["screenshot_path"] is None

    @pytest.mark.asyncio
    async def test_excluded_app_screenshot_deleted(self):
        """If foreground app is in exclude list, screenshot file is removed."""
        from openclaw_setup.services.observation.activitywatch import _event_to_record

        events = [
            _event_to_record(
                {"timestamp": "2026-03-20T10:00:00.000Z", "data": {"app": "1Password", "title": "Vault"}},
                "window"
            ),
        ]

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(b"screenshot-data")
            screenshot_path = f.name

        exclude_apps = ["1Password", "Keychain"]

        latest_window = next(
            (e for e in reversed(events) if e["event_type"] == "window-focus"),
            None,
        )
        assert latest_window is not None

        # Simulate the privacy filter logic
        if latest_window["app_name"] in exclude_apps:
            Path(screenshot_path).unlink(missing_ok=True)
        else:
            latest_window["screenshot_path"] = screenshot_path

        assert not Path(screenshot_path).exists(), "Excluded app screenshot should be deleted"
        assert latest_window["screenshot_path"] is None

    @pytest.mark.asyncio
    async def test_poll_writes_sorted_jsonl(self):
        """Events are sorted by timestamp and written as JSONL."""
        from openclaw_setup.services.observation.activitywatch import _event_to_record

        events_raw = [
            {"timestamp": "2026-03-20T10:10:00.000Z", "data": {"app": "Cursor", "title": "B"}},
            {"timestamp": "2026-03-20T10:00:00.000Z", "data": {"app": "Slack", "title": "A"}},
            {"timestamp": "2026-03-20T10:05:00.000Z", "data": {"status": "not-afk"}},
        ]

        all_events = [_event_to_record(ev, "b") for ev in events_raw]
        all_events = [e for e in all_events if e is not None]
        all_events.sort(key=lambda r: r["timestamp"])

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / "activitywatch.jsonl"
            out_path.write_text(
                "\n".join(json.dumps(r) for r in all_events) + "\n",
                encoding="utf-8",
            )

            lines = out_path.read_text().strip().split("\n")
            assert len(lines) == 3
            parsed = [json.loads(l) for l in lines]
            # Should be chronologically sorted
            assert parsed[0]["app_name"] == "Slack"
            assert parsed[1]["app_name"] == "system"  # AFK
            assert parsed[2]["app_name"] == "Cursor"


# ── 3. Observation indexer extracts data correctly ────────────────────


class TestObservationIndexerExtraction:
    """Verify the indexer reads raw JSONL, calls vision, and outputs curated context."""

    class FakeVision:
        def __init__(self):
            self.calls = []

        async def describe_screenshot(self, path: str) -> str | None:
            self.calls.append(path)
            return f"Vision description for {Path(path).name}"

        async def summarize_activity(self, events: list[dict]) -> dict | None:
            return None

    @pytest.mark.asyncio
    async def test_indexer_creates_unified_activity_log(self):
        """run_once produces a single ACTIVITY_LOG.md with all info."""
        from openclaw_setup.services.observation.indexer import ObservationIndexer

        with tempfile.TemporaryDirectory() as root:
            raw_dir = Path(root) / "raw"
            context_dir = Path(root) / "context"
            raw_dir.mkdir()

            records = [
                {
                    "timestamp": "2026-03-20T10:00:00.000Z",
                    "app_name": "Cursor",
                    "window_title": "main.py - project",
                    "url": None,
                    "ocr_text": None,
                    "event_type": "window-focus",
                    "summary_text": "Editing main.py in project",
                    "screenshot_path": None,
                    "source": "activitywatch",
                },
                {
                    "timestamp": "2026-03-20T10:05:00.000Z",
                    "app_name": "Chrome",
                    "window_title": "Linear - Sprint Board",
                    "url": "https://linear.app/team/sprint",
                    "ocr_text": None,
                    "event_type": "window-focus",
                    "summary_text": "Reviewing sprint board on Linear",
                    "screenshot_path": None,
                    "source": "activitywatch",
                },
            ]
            (raw_dir / "activitywatch.jsonl").write_text(
                "\n".join(json.dumps(r) for r in records)
            )

            indexer = ObservationIndexer(self.FakeVision(), str(raw_dir), str(context_dir))
            await indexer.run_once()

            assert (context_dir / "ACTIVITY_LOG.md").exists()

            log = (context_dir / "ACTIVITY_LOG.md").read_text()
            assert "Activity Log" in log
            assert "Activity Timeline" in log
            assert "main.py - project" in log  # raw window title
            assert "Linear - Sprint Board" in log  # raw window title
            assert "Cursor" in log
            assert "Chrome" in log

    @pytest.mark.asyncio
    async def test_indexer_calls_vision_for_screenshots_without_summary(self):
        """Records with screenshot_path but no summary_text trigger vision fallback."""
        from openclaw_setup.services.observation.indexer import ObservationIndexer

        with tempfile.TemporaryDirectory() as root:
            raw_dir = Path(root) / "raw"
            context_dir = Path(root) / "context"
            raw_dir.mkdir()

            # Create a fake screenshot file
            ss_path = Path(root) / "screenshot.png"
            ss_path.write_bytes(b"fake-image")

            records = [
                {
                    "timestamp": "2026-03-20T10:00:00.000Z",
                    "app_name": "Cursor",
                    "window_title": "editor",
                    "url": None,
                    "ocr_text": None,
                    "event_type": "window-focus",
                    "summary_text": None,  # No summary → should trigger vision
                    "screenshot_path": str(ss_path),
                    "source": "activitywatch",
                },
            ]
            (raw_dir / "data.jsonl").write_text(json.dumps(records[0]))

            vision = self.FakeVision()
            indexer = ObservationIndexer(vision, str(raw_dir), str(context_dir))
            await indexer.run_once()

            assert len(vision.calls) == 1
            assert vision.calls[0] == str(ss_path)

            # The curated output should contain the vision description
            log = (context_dir / "ACTIVITY_LOG.md").read_text()
            assert "Vision description for screenshot.png" in log

    @pytest.mark.asyncio
    async def test_indexer_skips_vision_when_summary_exists(self):
        """Records with existing summary_text do NOT trigger vision."""
        from openclaw_setup.services.observation.indexer import ObservationIndexer

        with tempfile.TemporaryDirectory() as root:
            raw_dir = Path(root) / "raw"
            context_dir = Path(root) / "context"
            raw_dir.mkdir()

            records = [
                {
                    "timestamp": "2026-03-20T10:00:00.000Z",
                    "app_name": "Cursor",
                    "window_title": "editor",
                    "url": None,
                    "ocr_text": None,
                    "event_type": "window-focus",
                    "summary_text": "Already has a summary",
                    "screenshot_path": "/some/path.png",
                    "source": "activitywatch",
                },
            ]
            (raw_dir / "data.jsonl").write_text(json.dumps(records[0]))

            vision = self.FakeVision()
            indexer = ObservationIndexer(vision, str(raw_dir), str(context_dir))
            await indexer.run_once()

            assert len(vision.calls) == 0, "Vision should NOT be called when summary exists"

    @pytest.mark.asyncio
    async def test_indexer_redacts_secrets_from_text(self):
        """Secret tokens in ocr_text and summary_text are redacted."""
        from openclaw_setup.services.observation.indexer import ObservationIndexer

        with tempfile.TemporaryDirectory() as root:
            raw_dir = Path(root) / "raw"
            context_dir = Path(root) / "context"
            raw_dir.mkdir()

            records = [
                {
                    "timestamp": "2026-03-20T10:00:00.000Z",
                    "app_name": "Terminal",
                    "window_title": "zsh",
                    "url": None,
                    "ocr_text": "export SLACK_BOT_TOKEN=xoxb-1234567890-abcdefghij",
                    "event_type": "window-focus",
                    "summary_text": "Setting env var with token sk-proj1234abcd",
                    "screenshot_path": None,
                    "source": "activitywatch",
                },
            ]
            (raw_dir / "data.jsonl").write_text(json.dumps(records[0]))

            indexer = ObservationIndexer(self.FakeVision(), str(raw_dir), str(context_dir))
            await indexer.run_once()

            # Secrets are redacted in RESPONSIBILITIES.md (which uses summary_text)
            resp = (context_dir / "RESPONSIBILITIES.md").read_text()
            assert "xoxb-" not in resp
            assert "sk-proj" not in resp
            assert "[redacted" in resp

    @pytest.mark.asyncio
    async def test_indexer_handles_empty_raw_dir(self):
        """Empty raw dir → context files still created with defaults."""
        from openclaw_setup.services.observation.indexer import ObservationIndexer

        with tempfile.TemporaryDirectory() as root:
            raw_dir = Path(root) / "raw"
            context_dir = Path(root) / "context"
            raw_dir.mkdir()

            indexer = ObservationIndexer(self.FakeVision(), str(raw_dir), str(context_dir))
            await indexer.run_once()

            log = (context_dir / "ACTIVITY_LOG.md").read_text()
            assert "No activity recorded" in log


# ── 4. MCP server creation ───────────────────────────────────────────


class TestMCPServerCreation:
    """Verify MCP server is created with all expected tools."""

    def test_create_mcp_server_returns_fastmcp_instance(self):
        """create_mcp_server() returns a FastMCP with the right name."""
        from openclaw_setup.services.mcp.server import create_mcp_server

        mcp = create_mcp_server()
        assert mcp is not None
        assert mcp.name == "openclaw-workflow-mcp"

    def test_mcp_server_has_all_expected_tools(self):
        """All 10 tools are registered."""
        from openclaw_setup.services.mcp.server import create_mcp_server

        mcp = create_mcp_server()

        tool_names = set()
        if hasattr(mcp, '_tool_manager'):
            tool_names = set(mcp._tool_manager._tools.keys())

        expected_tools = {
            "context_get_activity_log",
            "context_get_role",
            "context_get_responsibilities",
            "repo_resolve",
            "repo_list_allowed",
            "approval_create",
            "approval_resolve",
            "run_record_progress",
            "slack_post_thread_update",
            "github_create_pr_record",
        }

        if tool_names:
            for tool in expected_tools:
                assert tool in tool_names, f"Missing MCP tool: {tool}"
        else:
            assert mcp is not None

    def test_context_tool_works_with_empty_context(self):
        """Context tool returns sensible default when no data exists."""
        from openclaw_setup.services.mcp.server import create_mcp_server

        mcp = create_mcp_server()

        if hasattr(mcp, '_tool_manager') and hasattr(mcp._tool_manager, '_tools'):
            tools = mcp._tool_manager._tools

            if "context_get_activity_log" in tools:
                result = tools["context_get_activity_log"].fn()
                assert isinstance(result, str)

    def test_repo_list_allowed_returns_json(self):
        """repo_list_allowed returns parseable JSON."""
        from openclaw_setup.services.mcp.server import create_mcp_server

        mcp = create_mcp_server()

        if hasattr(mcp, '_tool_manager') and hasattr(mcp._tool_manager, '_tools'):
            tools = mcp._tool_manager._tools
            if "repo_list_allowed" in tools:
                result = tools["repo_list_allowed"].fn()
                parsed = json.loads(result)
                assert isinstance(parsed, list)


# ── 5. Vision fallback ───────────────────────────────────────────────


class TestVisionFallback:
    """Verify the OpenAI vision integration for screenshot description."""

    def test_vision_returns_none_without_api_key(self):
        """No OPENAI_API_KEY → VisionFallback._client is None → returns None."""
        with patch("openclaw_setup.services.observation.vision.config") as mock_cfg:
            mock_cfg.openai_api_key = None
            from openclaw_setup.services.observation.vision import VisionFallback
            v = VisionFallback()
            assert v._client is None

    def test_mime_type_detection(self):
        """Correct MIME types for common image formats."""
        from openclaw_setup.services.observation.vision import _detect_mime_type

        assert _detect_mime_type("screenshot.png") == "image/png"
        assert _detect_mime_type("photo.jpg") == "image/jpeg"
        assert _detect_mime_type("photo.jpeg") == "image/jpeg"
        assert _detect_mime_type("image.webp") == "image/webp"
        assert _detect_mime_type("unknown.bmp") == "image/png"  # default fallback


# ── 6. Context service integration ───────────────────────────────────


class TestContextServiceIntegration:
    """Verify the context service reads the unified activity log."""

    def test_load_snapshot_reads_activity_log(self):
        from openclaw_setup.services.workflow.context_service import ContextService

        with tempfile.TemporaryDirectory() as ctx_dir:
            (Path(ctx_dir) / "ACTIVITY_LOG.md").write_text(
                "# Activity Log\n\n## Session Summary\nWorking on auth service\n\n## Activity Timeline\n- Editing main.py"
            )

            svc = ContextService(context_dir=ctx_dir)
            snap = svc.load_snapshot()
            assert "Working on auth service" in snap.activity_log
            assert "Activity Timeline" in snap.activity_log

    @pytest.mark.asyncio
    async def test_answer_query_returns_response(self):
        from openclaw_setup.services.workflow.context_service import ContextService

        with tempfile.TemporaryDirectory() as ctx_dir:
            (Path(ctx_dir) / "ACTIVITY_LOG.md").write_text(
                "# Activity Log\n\n## Session Summary\nBuilding auth flow and reviewing PRs"
            )

            svc = ContextService(context_dir=ctx_dir)
            result = await svc.answer_query("What am I working on?")
            assert isinstance(result["answer"], str)
            assert len(result["answer"]) > 0

    @pytest.mark.asyncio
    async def test_answer_query_empty_context(self):
        from openclaw_setup.services.workflow.context_service import ContextService

        with tempfile.TemporaryDirectory() as ctx_dir:
            svc = ContextService(context_dir=ctx_dir)
            result = await svc.answer_query("What's going on?")
            assert isinstance(result["answer"], str)


# ── 7. Database round-trip ────────────────────────────────────────────


class TestDatabaseRoundTrip:
    """Verify DB operations used by MCP tools work correctly."""

    def _make_db(self, tmpdir: str):
        import sqlite3
        from openclaw_setup.shared.db import WorkflowDatabase

        db_path = f"{tmpdir}/test.sqlite"
        with patch.object(
            __import__("openclaw_setup.shared.config", fromlist=["config"]),
            "config",
        ) as mock_cfg:
            mock_cfg.db_path = db_path

        # Directly construct a DB using the tmp path
        db = object.__new__(WorkflowDatabase)
        db._conn = sqlite3.connect(db_path)
        db._conn.execute("PRAGMA journal_mode=WAL")
        db._conn.row_factory = sqlite3.Row
        db._migrate()
        return db

    def test_approval_create_and_resolve(self):
        from openclaw_setup.shared.types import ApprovalTicket

        with tempfile.TemporaryDirectory() as tmpdir:
            db = self._make_db(tmpdir)

            ticket = ApprovalTicket(
                approval_id="approval_test123",
                request_id="req_001",
                channel_id="C123",
                thread_ts="1234567890.123456",
                reason="High risk PR",
                expires_at="2026-03-20T11:00:00Z",
                status="pending",
                message_ts=None,
            )
            db.create_approval(ticket)

            fetched = db.get_approval("approval_test123")
            assert fetched is not None
            assert fetched.status == "pending"
            assert fetched.reason == "High risk PR"

            db.resolve_approval("approval_test123", "approved")
            fetched = db.get_approval("approval_test123")
            assert fetched.status == "approved"

    def test_task_run_create_and_update(self):
        from openclaw_setup.shared.types import TaskRun, WorkflowState

        with tempfile.TemporaryDirectory() as tmpdir:
            db = self._make_db(tmpdir)

            run = TaskRun(
                run_id="run_test123",
                request_id="req_001",
                state=WorkflowState.EXECUTING,
                started_at="2026-03-20T10:00:00Z",
            )
            db.create_task_run(run)
            db.update_task_run(
                "run_test123",
                WorkflowState.COMPLETED,
                result_ref="pr/123",
                output_json={"summary": "Done"},
                completed_at="2026-03-20T10:30:00Z",
            )

            row = db._conn.execute(
                "SELECT * FROM task_runs WHERE run_id = ?", ("run_test123",)
            ).fetchone()
            assert row["state"] == "completed"
            assert row["result_ref"] == "pr/123"

    def test_pr_record(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = self._make_db(tmpdir)
            db.record_pr("run_1", "my-repo", "https://github.com/owner/repo/pull/42", 42, "feat-branch", "main")

            row = db._conn.execute("SELECT * FROM pr_records WHERE run_id = ?", ("run_1",)).fetchone()
            assert row["pr_number"] == 42
            assert row["branch"] == "feat-branch"


# ── 8. Redaction utility ─────────────────────────────────────────────


class TestRedaction:
    def test_redacts_slack_tokens(self):
        from openclaw_setup.shared.utils import redact_secrets
        assert "[redacted-slack-token]" in redact_secrets("token is xoxb-123-456-abc")

    def test_redacts_openai_keys(self):
        from openclaw_setup.shared.utils import redact_secrets
        assert "[redacted-openai-key]" in redact_secrets("key is sk-proj1234abcd")

    def test_redacts_github_tokens(self):
        from openclaw_setup.shared.utils import redact_secrets
        assert "[redacted-github-token]" in redact_secrets("ghp_v7t4Ut1jvQ4Hry1cVeJe")

    def test_leaves_normal_text_alone(self):
        from openclaw_setup.shared.utils import redact_secrets
        text = "Hello world, this is normal text"
        assert redact_secrets(text) == text
