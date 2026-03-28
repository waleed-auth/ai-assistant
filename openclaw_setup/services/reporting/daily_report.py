from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from ...shared.config import config
from ...shared.db import WorkflowDatabase
from ...shared.logger import log, log_error
from ...shared.repo_registry import RepoRegistry
from ..linear.client import LinearClient, LinearIssue
from ..repo.git import list_commits_by_author
from ..slack.client import SlackNotifier
from ..workflow.time_service import TimeService

_PKT = timezone(timedelta(hours=5))
_LINEAR_TICKET_RE = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")


@dataclass
class RepoCommitSummary:
    repo_id: str
    count: int
    subjects: list[str]


@dataclass
class PullRequestSummary:
    repo_id: str
    branch: str
    base_branch: str
    pr_url: str


class DailyReportService:
    def __init__(
        self,
        *,
        db: WorkflowDatabase | None = None,
        notifier: SlackNotifier | None = None,
        registry: RepoRegistry | None = None,
        time_service: TimeService | None = None,
        linear: LinearClient | None = None,
        now_fn=None,
    ) -> None:
        self.db = db or WorkflowDatabase()
        self.notifier = notifier or SlackNotifier()
        self.registry = registry or RepoRegistry()
        self.time_service = time_service or TimeService()
        self.linear = linear or LinearClient()
        self._now_fn = now_fn or (lambda: datetime.now(_PKT))

    async def run_forever(self) -> None:
        if not config.daily_report_enabled:
            log("daily-report", "Daily report scheduler disabled")
            return

        log("daily-report", f"Daily report scheduler active for {config.daily_report_time} PKT")
        while True:
            try:
                await self.maybe_send_scheduled_report()
            except Exception as exc:
                log_error("daily-report", "Scheduled daily report failed", exc)
            await asyncio.sleep(30)

    async def maybe_send_scheduled_report(self) -> bool:
        if not config.daily_report_enabled:
            return False

        now = self._now_fn()
        target_hour, target_minute = self._parse_target_time(config.daily_report_time)
        if now.hour != target_hour or now.minute != target_minute:
            return False

        report_date = now.date().isoformat()
        report_key = f"daily-report:{config.owner_slack_user_id}"
        if self.db.has_scheduled_report(report_key, report_date):
            return False

        report = await self.build_daily_report()
        await self.notifier.post_direct_message_to_user(config.owner_slack_user_id, report)
        self.db.mark_scheduled_report_sent(report_key, report_date)
        log("daily-report", f"Sent daily report for {report_date}")
        return True

    async def build_daily_report(self) -> str:
        target_email = config.daily_report_email or "washraf@authornate.com"
        time_summary = self.time_service.get_daily_summary("today")
        commit_summaries = await self._collect_repo_commits(target_email)
        pull_requests = self._collect_pull_requests()
        touched_tickets = await self._resolve_touched_tickets(commit_summaries)

        lines = [
            "Daily report for today:",
            f"- Activity tracked: {time_summary.format_total()}",
        ]

        top_projects = time_summary.format_by_project(limit=3)
        if top_projects:
            project_bits = ", ".join(f"{item['project']} ({item['duration']})" for item in top_projects)
            lines.append(f"- Top projects/apps: {project_bits}")

        if commit_summaries:
            lines.append("- Repo commits:")
            for summary in commit_summaries:
                subjects = "; ".join(summary.subjects[:3])
                lines.append(f"  - {summary.repo_id}: {summary.count} commit(s) [{subjects}]")
        else:
            lines.append("- Repo commits: none found today")

        if pull_requests:
            lines.append("- GitHub PR activity:")
            for pr in pull_requests[:5]:
                lines.append(f"  - {pr.repo_id}: `{pr.branch}` -> `{pr.base_branch}` ({pr.pr_url})")
        else:
            lines.append("- GitHub PR activity: no PRs created today")

        if touched_tickets:
            lines.append("- Tickets touched:")
            for issue in touched_tickets[:5]:
                lines.append(f"  - {issue.identifier} [{issue.state_name or 'Unknown'}] {issue.title}")
        else:
            lines.append("- Tickets touched: none detected from today’s commits")

        if self.linear.enabled:
            try:
                assigned = await self.linear.list_assigned_issues(email=target_email, include_completed=False, limit=3)
                if assigned:
                    lines.append("- Currently assigned open tickets:")
                    for issue in assigned:
                        lines.append(f"  - {issue.identifier} [{issue.state_name or 'Unknown'}] {issue.title}")
            except Exception as exc:
                log_error("daily-report", "Failed to load assigned Linear issues", exc)

        return "\n".join(lines)

    def _parse_target_time(self, value: str) -> tuple[int, int]:
        hour_str, minute_str = value.strip().split(":", 1)
        return int(hour_str), int(minute_str)

    async def _collect_repo_commits(self, email: str) -> list[RepoCommitSummary]:
        since_pkt = self._now_fn().replace(hour=0, minute=0, second=0, microsecond=0)
        summaries: list[RepoCommitSummary] = []
        for repo in self.registry.list_allowed():
            try:
                commits = await list_commits_by_author(repo.local_path, email=email, since=since_pkt.isoformat())
            except Exception as exc:
                log_error("daily-report", f"Failed to read commits for {repo.repo_id}", exc)
                continue
            if not commits:
                continue
            summaries.append(
                RepoCommitSummary(
                    repo_id=repo.repo_id,
                    count=len(commits),
                    subjects=[commit["subject"] for commit in commits],
                )
            )
        return summaries

    async def _resolve_touched_tickets(self, commit_summaries: list[RepoCommitSummary]) -> list[LinearIssue]:
        if not self.linear.enabled:
            return []

        ticket_ids: list[str] = []
        for summary in commit_summaries:
            for subject in summary.subjects:
                match = _LINEAR_TICKET_RE.search(subject.upper())
                if match:
                    ticket_ids.append(match.group(1))

        seen: set[str] = set()
        issues: list[LinearIssue] = []
        for ticket_id in ticket_ids:
            if ticket_id in seen:
                continue
            seen.add(ticket_id)
            try:
                issues.append(await self.linear.get_issue(ticket_id))
            except Exception as exc:
                log_error("daily-report", f"Failed to resolve Linear issue {ticket_id}", exc)
        return issues

    def _collect_pull_requests(self) -> list[PullRequestSummary]:
        since_pkt = self._now_fn().replace(hour=0, minute=0, second=0, microsecond=0)
        rows = self.db.list_pr_records_since(since_pkt.astimezone(timezone.utc).isoformat())
        return [
            PullRequestSummary(
                repo_id=str(row["repo_id"]),
                branch=str(row["branch"]),
                base_branch=str(row["base_branch"]),
                pr_url=str(row["pr_url"]),
            )
            for row in rows
        ]
