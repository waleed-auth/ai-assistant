from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from ...shared.config import config, ensure_runtime_dirs
from ...shared.db import WorkflowDatabase
from ...shared.logger import log
from ...shared.repo_registry import RepoRegistry
from ...shared.types import ApprovalTicket, WorkflowState
from ...shared.utils import format_iso_now, make_id
from ..github.client import GithubClient
from ..slack.client import SlackNotifier
from ..workflow.context_service import ContextService
from ..workflow.time_service import TimeService


def create_mcp_server() -> FastMCP:
    ensure_runtime_dirs()
    db = WorkflowDatabase()
    registry = RepoRegistry()
    notifier = SlackNotifier()
    context_service = ContextService()
    time_service = TimeService()
    github = GithubClient()

    mcp = FastMCP("openclaw-workflow-mcp", host="127.0.0.1", port=config.mcp_port)

    @mcp.tool()
    def context_get_activity_log() -> str:
        """Read the unified activity log — contains session summary, active projects, and full activity timeline with screenshots"""
        snapshot = context_service.load_snapshot()
        return snapshot.activity_log or "No activity data yet."

    @mcp.tool()
    def context_get_role() -> str:
        """Read the user's role profile — who they are, their traits, and app usage"""
        snapshot = context_service.load_snapshot()
        return snapshot.role or "No role data yet."

    @mcp.tool()
    def context_get_responsibilities() -> str:
        """Read the user's current responsibilities — focus areas, active work, and recent tasks"""
        snapshot = context_service.load_snapshot()
        return snapshot.responsibilities or "No responsibilities data yet."

    @mcp.tool()
    def context_get_time_breakdown(query: str = "", period: str = "today") -> str:
        """Get time tracking breakdown — how long was spent on a project, app, or overall.

        Args:
            query: Optional filter — project name, app name, or keyword to match
                   against window titles (e.g. "ai-assistant", "Code", "Slack").
                   Leave empty for full breakdown.
            period: Time period — "today", "yesterday", "this_week", "last_7_days",
                    or an ISO date like "2026-03-20".
        """
        import json
        breakdown = time_service.query_time(
            query=query if query else None,
            period=period,
        )
        return json.dumps(breakdown.to_summary_dict(), indent=2)

    @mcp.tool()
    def repo_resolve(query: str) -> str:
        """Resolve an allowed repo id or alias"""
        import json
        resolved = registry.resolve(query)
        return json.dumps({
            "repo": resolved.repo.model_dump() if resolved.repo else None,
            "reason": resolved.reason,
            "candidates": resolved.candidates,
        }, indent=2)

    @mcp.tool()
    def repo_list_allowed() -> str:
        """List registered repos"""
        import json
        return json.dumps([e.model_dump() for e in registry.list_allowed()], indent=2)

    @mcp.tool()
    def approval_create(
        request_id: str,
        channel_id: str,
        thread_ts: str,
        reason: str,
        expires_at: str | None = None,
    ) -> str:
        """Create an approval ticket record"""
        import json
        from datetime import datetime, timezone, timedelta
        ticket = ApprovalTicket(
            approval_id=make_id("approval"),
            request_id=request_id,
            channel_id=channel_id,
            thread_ts=thread_ts,
            reason=reason,
            expires_at=expires_at or (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(),
            status="pending",
            message_ts=None,
        )
        db.create_approval(ticket)
        return json.dumps(ticket.model_dump(), indent=2)

    @mcp.tool()
    def approval_resolve(approval_id: str, decision: str) -> str:
        """Resolve an approval ticket"""
        db.resolve_approval(approval_id, decision)
        return f"Approval {approval_id} marked {decision}."

    @mcp.tool()
    def run_record_progress(
        run_id: str,
        state: str,
        result_ref: str | None = None,
        summary: str | None = None,
    ) -> str:
        """Update task run progress in the audit store"""
        ws = WorkflowState(state)
        db.update_task_run(
            run_id, ws,
            result_ref=result_ref,
            output_json={"summary": summary} if summary else None,
            completed_at=format_iso_now() if ws in (WorkflowState.COMPLETED, WorkflowState.FAILED) else None,
        )
        return f"Run {run_id} updated to {state}."

    @mcp.tool()
    async def slack_post_thread_update(channel_id: str, thread_ts: str, text: str) -> str:
        """Post a reply into a Slack thread"""
        ts = await notifier.post_thread_update(channel_id, thread_ts, text)
        return f"Slack message posted at {ts or 'unknown-ts'}."

    @mcp.tool()
    async def github_create_pr_record(
        run_id: str,
        repo_id: str,
        github_repo: str,
        title: str,
        body: str,
        branch: str,
        base_branch: str,
    ) -> str:
        """Create a GitHub PR and record it in the audit store"""
        import json
        pr = await github.create_pull_request(
            github_repo=github_repo,
            title=title,
            body=body,
            head=branch,
            base=base_branch,
        )
        db.record_pr(run_id, repo_id, pr.url, pr.number, branch, base_branch)
        return json.dumps({"url": pr.url, "number": pr.number}, indent=2)

    # Register tools for in-process access by the orchestrator
    from .client import register_tools
    register_tools({
        "context_get_activity_log": context_get_activity_log,
        "context_get_role": context_get_role,
        "context_get_responsibilities": context_get_responsibilities,
        "context_get_time_breakdown": context_get_time_breakdown,
        "repo_resolve": repo_resolve,
        "repo_list_allowed": repo_list_allowed,
        "slack_post_thread_update": slack_post_thread_update,
    })

    return mcp


def start_custom_mcp_server() -> None:
    mcp = create_mcp_server()
    log("custom-mcp", f"Starting MCP server on http://127.0.0.1:{config.mcp_port}")
    mcp.run(transport="streamable-http")
