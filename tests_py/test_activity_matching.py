import json
import tempfile
from pathlib import Path
from datetime import datetime, timezone

from openclaw_setup.services.workflow.context_service import ContextService
from openclaw_setup.services.workflow.time_service import ActivityMatch, TimeService


def test_find_activity_match_uses_best_time_candidate_and_aligned_screenshot():
    with tempfile.TemporaryDirectory() as root:
        raw_dir = Path(root) / "raw"
        shots_dir = Path(root) / "shots"
        raw_dir.mkdir()
        shots_dir.mkdir()

        shot_1 = shots_dir / "screenshot_2026-03-29T08-40-00Z.png"
        shot_2 = shots_dir / "screenshot_2026-03-29T08-41-00Z.png"
        shot_1.write_bytes(b"a")
        shot_2.write_bytes(b"b")

        records = [
            {
                "timestamp": "2026-03-29T01:40:00+00:00",
                "app_name": "Slack",
                "window_title": "random channel",
                "url": None,
                "ocr_text": None,
                "event_type": "window-snapshot",
                "summary_text": None,
                "screenshot_path": None,
                "source": "activitywatch",
            },
            {
                "timestamp": "2026-03-29T08:40:00+00:00",
                "app_name": "Code",
                "window_title": "context_service.py - ai-assistant-openclaw",
                "url": None,
                "ocr_text": None,
                "event_type": "window-snapshot",
                "summary_text": None,
                "screenshot_path": str(shot_1),
                "source": "activitywatch",
            },
            {
                "timestamp": "2026-03-29T08:41:00+00:00",
                "app_name": "Google Chrome",
                "window_title": "Toyota Hilux review - YouTube",
                "url": "https://youtube.com/watch?v=1",
                "ocr_text": None,
                "event_type": "window-snapshot",
                "summary_text": None,
                "screenshot_path": str(shot_2),
                "source": "activitywatch",
            },
        ]
        (raw_dir / "activitywatch-2026-03-29.jsonl").write_text(
            "\n".join(json.dumps(r) for r in records) + "\n",
            encoding="utf-8",
        )

        svc = TimeService(raw_dir=str(raw_dir))
        match = svc.find_activity_match(period="today", target_times=["01:40", "13:40"], query="what was i doing around 1:40")

        assert match is not None
        assert match.matched_event["app_name"] == "Code"
        assert match.screenshot_path == str(shot_1)


def test_current_activity_prefers_latest_snapshot():
    with tempfile.TemporaryDirectory() as root:
        raw_dir = Path(root) / "raw"
        raw_dir.mkdir()

        records = [
            {
                "timestamp": "2026-03-29T08:55:00+00:00",
                "app_name": "Code",
                "window_title": "older.py - ai-assistant-openclaw",
                "url": None,
                "ocr_text": None,
                "event_type": "window-focus",
                "summary_text": None,
                "screenshot_path": None,
                "source": "activitywatch",
            },
            {
                "timestamp": "2026-03-29T09:00:00+00:00",
                "app_name": "Code",
                "window_title": "latest.py - ai-assistant-openclaw",
                "url": None,
                "ocr_text": None,
                "event_type": "window-snapshot",
                "summary_text": None,
                "screenshot_path": None,
                "source": "activitywatch",
            },
        ]
        (raw_dir / "activitywatch-2026-03-29.jsonl").write_text(
            "\n".join(json.dumps(r) for r in records) + "\n",
            encoding="utf-8",
        )

        svc = TimeService(raw_dir=str(raw_dir))
        match = svc.find_activity_match(period="2026-03-29", target_times=["14:00"])

        assert match is not None
        assert match.matched_event["window_title"] == "latest.py - ai-assistant-openclaw"


def test_context_service_extracts_ambiguous_time_candidates():
    service = ContextService()
    assert service._extract_target_time_candidates("around 1:40, what was I doing?") == ["01:40", "13:40"]
    assert service._extract_target_time_candidates("what was I doing at 2:19 pm?") == ["14:19"]


def test_fact_based_activity_answer_uses_matched_event_and_nearby_context():
    service = ContextService()
    matched = {
        "_parsed_ts": datetime(2026, 3, 29, 9, 19, 43, tzinfo=timezone.utc),
        "timestamp": "2026-03-29T09:19:43+00:00",
        "app_name": "Google Chrome",
        "window_title": "Bugatti Divo vs Koenigsegg Jesko - YouTube",
    }
    nearby = [
        matched,
        {
            "_parsed_ts": datetime(2026, 3, 29, 9, 20, 5, tzinfo=timezone.utc),
            "timestamp": "2026-03-29T09:20:05+00:00",
            "app_name": "Code",
            "window_title": "context_service.py — ai-assistant-openclaw",
        },
        {
            "_parsed_ts": datetime(2026, 3, 29, 9, 20, 34, tzinfo=timezone.utc),
            "timestamp": "2026-03-29T09:20:34+00:00",
            "app_name": "Slack",
            "window_title": "waleed-assistant-test - Slack",
        },
    ]
    match = ActivityMatch(
        target_time=datetime(2026, 3, 29, 9, 19, 0, tzinfo=timezone.utc),
        matched_event=matched,
        nearby_events=nearby,
        screenshot_path="/tmp/shot.png",
        distance_seconds=43.0,
    )

    answer = service._build_fact_based_activity_answer("what are you doing at 2:19 PM", match, "specific_time_activity")

    assert "Around 2:19 PM" in answer
    assert "Chrome open" in answer or "Chrome open on a YouTube video" in answer or "I had Chrome open" in answer
    assert "Bugatti Divo" in answer
    assert "I also had" in answer
    assert "VS Code" in answer or "Slack" in answer


def test_fact_based_activity_answer_normalizes_screenshot_titles_and_codex():
    service = ContextService()
    matched = {
        "_parsed_ts": datetime(2026, 3, 29, 10, 18, 29, tzinfo=timezone.utc),
        "timestamp": "2026-03-29T10:18:29+00:00",
        "app_name": "Code",
        "window_title": "screenshot_2026-03-29T09-58-34Z.png — ai-assistant-openclaw",
    }
    nearby = [
        matched,
        {
            "_parsed_ts": datetime(2026, 3, 29, 10, 18, 10, tzinfo=timezone.utc),
            "timestamp": "2026-03-29T10:18:10+00:00",
            "app_name": "Codex",
            "window_title": "Codex",
        },
        {
            "_parsed_ts": datetime(2026, 3, 29, 10, 18, 15, tzinfo=timezone.utc),
            "timestamp": "2026-03-29T10:18:15+00:00",
            "app_name": "Code",
            "window_title": "screenshot_2026-03-29T09-58-34Z.png — ai-assistant-openclaw",
        },
    ]
    match = ActivityMatch(
        target_time=None,
        matched_event=matched,
        nearby_events=nearby,
        screenshot_path="/tmp/shot.png",
        distance_seconds=0.0,
    )

    answer = service._build_fact_based_activity_answer("what are you doing now", match, "current_activity")

    assert "reviewing a saved screenshot" in answer
    assert "screenshot_2026" not in answer
    assert "Codex open" in answer or "I had Codex open" in answer
