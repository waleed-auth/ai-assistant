from dataclasses import dataclass
from datetime import datetime, timezone, timedelta

import pytest

from openclaw_setup.services.reporting.daily_report import DailyReportService, RepoCommitSummary
from openclaw_setup.services.workflow.time_service import TimeBreakdown


@dataclass
class _FakeIssue:
    identifier: str
    title: str
    state_name: str | None = "Todo"


class _FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def post_direct_message_to_user(self, user_id: str, text: str) -> str:
        self.sent.append((user_id, text))
        return "123.456"


class _FakeDb:
    def __init__(self) -> None:
        self.sent = set()

    def has_scheduled_report(self, report_key: str, report_date: str) -> bool:
        return (report_key, report_date) in self.sent

    def mark_scheduled_report_sent(self, report_key: str, report_date: str) -> None:
        self.sent.add((report_key, report_date))

    def list_pr_records_since(self, created_at: str):
        return [
            {
                "repo_id": "platform-cgg",
                "branch": "feature/scl-224-improve-readme",
                "base_branch": "staging",
                "pr_url": "https://github.com/scalecrx/platform-cgg/pull/12",
            }
        ]


class _FakeRegistry:
    def list_allowed(self):
        return []


class _FakeTimeService:
    def get_daily_summary(self, period: str = "today") -> TimeBreakdown:
        breakdown = TimeBreakdown(total_seconds=7200)
        breakdown.by_project = {"ai-assistant-openclaw": 3600, "platform-cgg": 1800}
        return breakdown


class _FakeLinear:
    enabled = True

    async def list_assigned_issues(self, email: str, include_completed: bool, limit: int):
        return [_FakeIssue(identifier="SCL-224", title="Improve readme of platform-cgg")]

    async def get_issue(self, ticket_id: str):
        return _FakeIssue(identifier=ticket_id, title="Improve readme of platform-cgg")


class _DailyReportService(DailyReportService):
    async def _collect_repo_commits(self, email: str) -> list[RepoCommitSummary]:
        return [
            RepoCommitSummary(
                repo_id="platform-cgg",
                count=2,
                subjects=["SCL-224: improve readme", "chore: tidy docs"],
            )
        ]


@pytest.mark.asyncio
async def test_build_daily_report_includes_activity_commits_and_tickets():
    service = _DailyReportService(
        db=_FakeDb(),
        notifier=_FakeNotifier(),
        registry=_FakeRegistry(),
        time_service=_FakeTimeService(),
        linear=_FakeLinear(),
        now_fn=lambda: datetime(2026, 3, 25, 18, 30, tzinfo=timezone(timedelta(hours=5))),
    )

    report = await service.build_daily_report()

    assert "Activity tracked: 2h" in report
    assert "platform-cgg: 2 commit(s)" in report
    assert "GitHub PR activity:" in report
    assert "feature/scl-224-improve-readme" in report
    assert "SCL-224 [Todo] Improve readme of platform-cgg" in report
