from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone, timedelta

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ...shared.config import config, ensure_runtime_dirs
from ...shared.db import WorkflowDatabase
from ...shared.logger import log, log_error
from ...shared.repo_registry import RepoRegistry
from ...shared.types import (
    ApprovalTicket,
    Capability,
    RepoRegistryEntry,
    RiskLevel,
    SlackEventEnvelope,
    TaskPlan,
    TaskRun,
    WorkflowRequest,
    WorkflowKind,
    WorkflowState,
)
from ...shared.utils import format_iso_now, make_id, truncate
from ..github.client import GithubClient
from ..linear.client import LinearClient, LinearIssue
from ..openclaw.invoker import invoke_openclaw_task
from ..repo.git import (
    cleanup_transient_files,
    commit_all,
    ensure_branch,
    get_changed_files,
    get_latest_commit,
    inspect_repo,
    push_branch,
    resolve_verification_commands,
    run_repo_checks,
)
from ..slack.client import SlackNotifier
from .classifier import classify_request
from .context_service import ContextService
from .policy import build_task_plan, evaluate_policy
from .policy import LINEAR_TICKET_RE


class WorkflowOrchestrator:
    def __init__(self) -> None:
        self.db = WorkflowDatabase()
        self.registry = RepoRegistry()
        self.notifier = SlackNotifier()
        self.context_service = ContextService()
        self.github = GithubClient()
        self.linear = LinearClient()

    def build_app(self) -> FastAPI:
        ensure_runtime_dirs()
        app = FastAPI()

        @app.get("/health")
        async def health() -> dict:
            return {"ok": True}

        @app.post("/internal/slack/events")
        async def slack_events(request: Request) -> JSONResponse:
            body = await request.json()
            envelope = SlackEventEnvelope.model_validate(body)
            asyncio.create_task(self.process_slack_event(envelope))
            return JSONResponse({"ok": True}, status_code=202)

        @app.post("/internal/slack/approvals")
        async def slack_approvals(request: Request) -> JSONResponse:
            body = await request.json()
            approval_id = body.get("approval_id")
            decision = body.get("decision")
            user_id = body.get("user_id")
            if not approval_id or not decision or not user_id:
                return JSONResponse({"ok": False, "error": "Invalid approval payload"}, status_code=400)
            asyncio.create_task(self.process_approval(approval_id, decision, user_id))
            return JSONResponse({"ok": True}, status_code=202)

        return app

    async def process_slack_event(self, envelope: SlackEventEnvelope) -> None:
        try:
            thread_context = self.db.get_thread_messages(envelope.channel_id, envelope.thread_ts, 12)
            linear_issue = await self._resolve_linear_issue(envelope.text)
            effective_text = self._build_effective_text(envelope.text, linear_issue)

            # Classify based on current message (for repo resolution accuracy)
            # but pass thread context separately for the LLM classifier
            thread_text = "\n".join(thread_context) if thread_context else ""
            full_context = f"{thread_text}\n{effective_text}" if thread_text else effective_text
            # Classify with full context for intent, but resolve repo from current message only
            classification = classify_request(envelope.text, self.registry.list_allowed())
            # If no repo found in current message, try thread context
            if not classification.repo_query and thread_text:
                from .classifier import extract_repo_query
                classification.repo_query = extract_repo_query(thread_text, self.registry.list_allowed())
            if not classification.repo_query and linear_issue:
                from .classifier import extract_repo_query
                classification.repo_query = extract_repo_query(effective_text, self.registry.list_allowed())
            context_refs = self.context_service.get_context_refs(envelope.text)

            request = WorkflowRequest(
                request_id=make_id("req"),
                event_id=envelope.event_id,
                kind=classification.kind,
                repo_id=classification.repo_query,
                thread_context=thread_context,
                user_context_refs=context_refs,
                risk_level=classification.risk_level,
                raw_text=envelope.text,
                state=WorkflowState.RECEIVED,
                policy_json={"classification": {
                    "kind": classification.kind.value,
                    "repo_query": classification.repo_query,
                    "capabilities": [c.value for c in classification.capabilities],
                    "risk_level": classification.risk_level.value,
                    "reasons": classification.reasons,
                }},
            )
            if linear_issue:
                request.policy_json["linear"] = {
                    "ticket_id": linear_issue.identifier,
                    "title": linear_issue.title,
                    "url": linear_issue.url,
                    "team_key": linear_issue.team_key,
                }

            self.db.create_workflow_request(request)
            self.db.update_workflow_request_state(request.request_id, WorkflowState.ANALYZING)

            # Treat ambiguous messages as queries — respond naturally
            if classification.kind in (WorkflowKind.CLARIFICATION_NEEDED, WorkflowKind.QUERY):
                await self._handle_query(request, envelope, classification.repo_query)
                return

            # Handle ticket-only creation (no code execution)
            if classification.kind == WorkflowKind.CREATE_TICKET:
                await self._handle_create_ticket(request, envelope, linear_issue)
                return

            await self._handle_task(
                request, envelope, classification.repo_query,
                classification.capabilities, classification.risk_level,
                effective_text,
                linear_issue,
            )
        except Exception as error:
            log_error("workflow-orchestrator", "Failed to process Slack event", error)
            await self.notifier.post_thread_update(
                envelope.channel_id, envelope.thread_ts,
                "Something went wrong on my end, let me look into it.",
            )

    async def process_approval(self, approval_id: str, decision: str, user_id: str) -> None:
        try:
            approval = self.db.get_approval(approval_id)
            if not approval or approval.status.value != "pending":
                return

            self.db.resolve_approval(approval_id, decision)
            request = self.db.get_workflow_request(approval.request_id)
            if not request:
                return

            envelope = self.db.get_slack_event(request.event_id)
            if not envelope:
                return

            if decision == "rejected":
                self.db.update_workflow_request_state(request.request_id, WorkflowState.FAILED)
                await self.notifier.post_thread_update(
                    approval.channel_id, approval.thread_ts,
                    "Approval rejected. I did not execute the task.",
                )
                return

            await self.notifier.post_thread_update(
                approval.channel_id, approval.thread_ts, "Approval received. Executing now.",
            )
            resolution = self.registry.resolve(request.repo_id)
            if not resolution.repo:
                self.db.update_workflow_request_state(request.request_id, WorkflowState.FAILED)
                await self.notifier.post_thread_update(
                    approval.channel_id, approval.thread_ts,
                    "The approved task no longer resolves to a local registered repo.",
                )
                return

            policy = request.policy_json
            task_plan_data = policy.get("taskPlan")
            if not task_plan_data:
                self.db.update_workflow_request_state(request.request_id, WorkflowState.FAILED)
                await self.notifier.post_thread_update(
                    approval.channel_id, approval.thread_ts,
                    "I lost the task plan that was awaiting approval.",
                )
                return

            task_plan = TaskPlan.model_validate(task_plan_data)
            await self._execute_task(request, envelope, resolution.repo, task_plan)
        except Exception as error:
            log_error("workflow-orchestrator", "Failed to process approval action", error)

    async def _handle_query(
        self, request: WorkflowRequest, envelope: SlackEventEnvelope, repo_hint: str | None
    ) -> None:
        linear_response = await self._handle_linear_query(envelope.text)
        if linear_response:
            await self.notifier.post_thread_update(
                envelope.channel_id,
                envelope.thread_ts,
                linear_response,
            )
            self.db.update_workflow_request_state(request.request_id, WorkflowState.COMPLETED)
            return

        repo_summary: str | None = None
        if repo_hint:
            resolved = self.registry.resolve(repo_hint)
            if resolved.repo:
                try:
                    state = await inspect_repo(resolved.repo.local_path)
                    repo_summary = f"Repo {resolved.repo.repo_id} is on branch {state.branch} and the working tree is {'clean' if state.is_clean else 'dirty'}."
                except Exception as error:
                    repo_summary = f"Repo {resolved.repo.repo_id} could not be inspected: {error}"

        # Include thread context so LLM can handle follow-up questions
        thread_msgs = request.thread_context
        query_with_context = envelope.text
        if thread_msgs:
            query_with_context = "Previous messages in thread:\n" + "\n".join(thread_msgs[-6:]) + "\n\nLatest message: " + envelope.text

        response = await self.context_service.answer_query(query_with_context, repo_summary)
        answer_text = str(response['answer'])
        screenshot = response.get("screenshot") if config.screenshot_share else None
        if screenshot:
            await self.notifier.post_thread_with_screenshot(
                envelope.channel_id,
                envelope.thread_ts,
                answer_text,
                screenshot,
            )
        else:
            await self.notifier.post_thread_update(
                envelope.channel_id,
                envelope.thread_ts,
                answer_text,
            )
        # Store the assistant's reply so thread context includes both sides
        self._store_assistant_reply(envelope, answer_text)
        self.db.update_workflow_request_state(request.request_id, WorkflowState.COMPLETED)

    async def _handle_create_ticket(
        self,
        request: WorkflowRequest,
        envelope: SlackEventEnvelope,
        linear_issue: LinearIssue | None,
    ) -> None:
        """Handle ticket-only creation — no code execution."""
        if not self.linear.enabled:
            await self.notifier.post_thread_update(
                envelope.channel_id, envelope.thread_ts,
                "Linear is not configured. Set LINEAR_API_KEY in .env to create tickets.",
            )
            self.db.update_workflow_request_state(request.request_id, WorkflowState.FAILED)
            return

        # If a ticket was already referenced in the message, just show it
        if linear_issue:
            await self.notifier.post_thread_update(
                envelope.channel_id, envelope.thread_ts,
                f"This ticket already exists: {linear_issue.identifier} — {linear_issue.title}\n{linear_issue.url or ''}",
            )
            self.db.update_workflow_request_state(request.request_id, WorkflowState.COMPLETED)
            return

        # Search for existing tickets first
        try:
            existing = await self.linear.search_issues(envelope.text)
            if existing:
                linear_issue = existing[0]
                await self.notifier.post_thread_update(
                    envelope.channel_id, envelope.thread_ts,
                    f"Found an existing ticket that matches: {linear_issue.identifier} — {linear_issue.title}\n{linear_issue.url or ''}",
                )
                self.db.update_workflow_request_state(request.request_id, WorkflowState.COMPLETED)
                return
        except Exception as exc:
            log_error("workflow-orchestrator", "Linear search failed during ticket creation", exc)

        # Create a new ticket
        try:
            # Strip "create ticket" type prefixes to get a clean title
            clean_text = re.sub(
                r"^(create\s+a?\s*ticket\s*(for|about|to|:)?|log\s+a?\s*ticket\s*(for|about|:)?|file\s+a?\s*bug\s*(for|about|:)?|add\s+to\s+linear\s*:?)\s*",
                "", envelope.text, flags=re.IGNORECASE,
            ).strip()
            ticket_title = truncate(clean_text or envelope.text, 100)
            linear_issue = await self.linear.create_issue(
                title=ticket_title,
                description=f"Created from Slack.\n\nOriginal message:\n> {envelope.text}",
            )
            await self.notifier.post_thread_update(
                envelope.channel_id, envelope.thread_ts,
                f"Created Linear ticket: {linear_issue.identifier} — {linear_issue.title}\n{linear_issue.url or ''}",
            )
            self._store_assistant_reply(
                envelope,
                f"Created Linear ticket: {linear_issue.identifier} — {linear_issue.title}",
            )
            self.db.update_workflow_request_state(request.request_id, WorkflowState.COMPLETED)
        except Exception as exc:
            log_error("workflow-orchestrator", "Failed to create Linear ticket", exc)
            await self.notifier.post_thread_update(
                envelope.channel_id, envelope.thread_ts,
                f"Failed to create Linear ticket: {exc}",
            )
            self.db.update_workflow_request_state(request.request_id, WorkflowState.FAILED)

    async def _handle_task(
        self,
        request: WorkflowRequest,
        envelope: SlackEventEnvelope,
        repo_hint: str | None,
        capabilities: list[Capability],
        risk_level: RiskLevel,
        effective_text: str,
        linear_issue: LinearIssue | None,
    ) -> None:
        resolved = self.registry.resolve(repo_hint)
        if not resolved.repo:
            repos_list = ", ".join(resolved.candidates)
            await self.notifier.post_thread_update(
                envelope.channel_id,
                envelope.thread_ts,
                f"Which repo should I work on? I have: {repos_list}",
            )
            self.db.update_workflow_request_state(request.request_id, WorkflowState.COMPLETED)
            return

        repo = resolved.repo
        repo_state = await inspect_repo(repo.local_path)
        if self._is_pr_followup_request(envelope.text, capabilities):
            await self._handle_pr_followup(request, envelope, repo, repo_state)
            return
        if not repo_state.is_clean:
            self.db.update_workflow_request_state(request.request_id, WorkflowState.FAILED)
            await self.notifier.post_thread_update(
                envelope.channel_id,
                envelope.thread_ts,
                f"Heads up — `{repo.repo_id}` has uncommitted changes on `{repo_state.branch}`. Let me clean that up first or you can commit/stash those changes.",
            )
            return

        # Always search/create Linear ticket for tasks when Linear is configured
        if not linear_issue and self.linear.enabled:
            try:
                existing = await self.linear.search_issues(envelope.text)
                if existing:
                    linear_issue = existing[0]
                    await self.notifier.post_thread_update(
                        envelope.channel_id,
                        envelope.thread_ts,
                        f"Found existing ticket: {linear_issue.identifier} — {linear_issue.title}",
                    )
                    log("workflow-orchestrator", f"Matched existing Linear ticket: {linear_issue.identifier}")
            except Exception as exc:
                log_error("workflow-orchestrator", "Linear ticket search failed", exc)

            if not linear_issue:
                try:
                    ticket_title = truncate(envelope.text, 100)
                    linear_issue = await self.linear.create_issue(
                        title=ticket_title,
                        description=f"Created from Slack by workflow automation.\n\nOriginal message:\n> {envelope.text}",
                    )
                    await self.notifier.post_thread_update(
                        envelope.channel_id,
                        envelope.thread_ts,
                        f"Created Linear ticket: {linear_issue.identifier} — {linear_issue.url}",
                    )
                    log("workflow-orchestrator", f"Auto-created Linear ticket: {linear_issue.identifier}")
                except Exception as exc:
                    log_error("workflow-orchestrator", "Linear ticket creation failed", exc)

        decision = evaluate_policy(effective_text, capabilities, risk_level)
        task_plan = build_task_plan(
            effective_text,
            repo,
            decision,
            branch_nonce=request.request_id.split("-", 1)[-1][:8],
            linear_ticket_id=linear_issue.identifier if linear_issue else None,
            linear_ticket_title=linear_issue.title if linear_issue else None,
            linear_ticket_url=linear_issue.url if linear_issue else None,
            linear_internal_id=linear_issue.id if linear_issue else None,
        )
        self.db.update_workflow_request_state(
            request.request_id,
            WorkflowState.ANALYZING,
            {
                "classification": request.policy_json.get("classification"),
                "policy": {
                    "allowed_capabilities": [c.value for c in decision.allowed_capabilities],
                    "needs_approval": decision.needs_approval,
                    "reasons": decision.reasons,
                    "risk_level": decision.risk_level.value,
                },
                "taskPlan": task_plan.model_dump(),
            },
        )

        if task_plan.needs_approval:
            approval = ApprovalTicket(
                approval_id=make_id("approval"),
                request_id=request.request_id,
                channel_id=envelope.channel_id,
                thread_ts=envelope.thread_ts,
                reason=" ".join(decision.reasons),
                expires_at=(datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(),
                status="pending",
                message_ts=None,
            )
            self.db.create_approval(approval)
            self.db.update_workflow_request_state(request.request_id, WorkflowState.NEEDS_APPROVAL)

            message_ts = await self.notifier.post_approval_request(
                envelope.channel_id,
                envelope.thread_ts,
                approval.approval_id,
                f"Approval needed for repo `{repo.repo_id}`.\n\nPlan: {truncate(task_plan.goal, 500)}\nBranch: `{task_plan.target_branch}`\nReason: {' '.join(decision.reasons)}",
            )
            if message_ts:
                self.db.attach_approval_message(approval.approval_id, message_ts)
            return

        await self._execute_task(request, envelope, repo, task_plan)

    async def _execute_task(
        self,
        request: WorkflowRequest,
        envelope: SlackEventEnvelope,
        repo: RepoRegistryEntry,
        task_plan: TaskPlan,
    ) -> None:
        run = TaskRun(
            run_id=make_id("run"),
            request_id=request.request_id,
            state=WorkflowState.EXECUTING,
            started_at=format_iso_now(),
        )
        self.db.create_task_run(run)
        self.db.update_workflow_request_state(request.request_id, WorkflowState.EXECUTING)

        base_branch = repo.staging_branch or repo.default_branch
        await self.notifier.post_thread_update(
            envelope.channel_id,
            envelope.thread_ts,
            f"On it — working in `{repo.repo_id}` on branch `{task_plan.target_branch}`.",
        )

        try:
            await ensure_branch(repo.local_path, repo.git_remote, base_branch, task_plan.target_branch)
            context_resp = await self.context_service.answer_query("what am I focused on today?")
            context_summary = str(context_resp["answer"])
            openclaw_result = await invoke_openclaw_task(
                repo=repo,
                task_plan=task_plan,
                current_branch=base_branch,
                base_branch=base_branch,
                context_summary=str(context_summary),
            )

            self.db.update_task_run(
                run.run_id, WorkflowState.EXECUTING,
                output_json={"openclaw": {"raw_output": openclaw_result.raw_output, "parsed_output": openclaw_result.parsed_output}},
            )

            changed_files = await get_changed_files(repo.local_path)
            removed_transient = await cleanup_transient_files(repo.local_path, changed_files)
            if removed_transient:
                await self.notifier.post_thread_update(
                    envelope.channel_id,
                    envelope.thread_ts,
                    "Cleaned temporary files left by the coding run: "
                    + ", ".join(f"`{path}`" for path in removed_transient),
                )
                changed_files = await get_changed_files(repo.local_path)
            scope_error = self._validate_task_scope(task_plan.goal, changed_files)
            if scope_error:
                self.db.update_workflow_request_state(request.request_id, WorkflowState.FAILED)
                self.db.update_task_run(
                    run.run_id,
                    WorkflowState.FAILED,
                    output_json={
                        "openclaw": {"raw_output": openclaw_result.raw_output},
                        "changed_files": changed_files,
                        "scope_error": scope_error,
                    },
                    completed_at=format_iso_now(),
                )
                await self.notifier.post_thread_update(
                    envelope.channel_id,
                    envelope.thread_ts,
                    scope_error,
                )
                return

            self.db.update_workflow_request_state(request.request_id, WorkflowState.VERIFYING)
            await self.notifier.post_thread_update(
                envelope.channel_id, envelope.thread_ts,
                "Execution finished. Verifying repo checks.",
            )

            verification_commands = resolve_verification_commands(repo.local_path, repo.checks)
            if verification_commands:
                await self.notifier.post_thread_update(
                    envelope.channel_id,
                    envelope.thread_ts,
                    "Running verification checks: " + ", ".join(f"`{command}`" for command in verification_commands),
                )
            check_results = await run_repo_checks(repo.local_path, verification_commands)
            failing_check = next((r for r in check_results if not r["ok"]), None)
            if failing_check:
                self.db.update_workflow_request_state(request.request_id, WorkflowState.FAILED)
                self.db.update_task_run(
                    run.run_id, WorkflowState.FAILED,
                    output_json={"openclaw": {"raw_output": openclaw_result.raw_output}, "checks": check_results},
                    completed_at=format_iso_now(),
                )
                await self.notifier.post_thread_update(
                    envelope.channel_id, envelope.thread_ts,
                    f"Repo check failed: `{failing_check['command']}`\n\n{truncate(str(failing_check['output']), 1200)}",
                )
                return

            commit_sha: str | None = None
            ticket_match = LINEAR_TICKET_RE.search(task_plan.goal.upper())
            ticket_id = ticket_match.group(1) if ticket_match else None
            commit_summary = truncate(LINEAR_TICKET_RE.sub("", task_plan.goal).strip(" -:\n\t") or task_plan.goal, 60)
            commit_message = f"{ticket_id}: {commit_summary}" if ticket_id else f"feat: {commit_summary}"
            if Capability.REPO_COMMIT in task_plan.allowed_capabilities:
                commit_sha = await commit_all(repo.local_path, commit_message)

            pr_url: str | None = None
            if (
                commit_sha
                and repo.github_repo
                and Capability.REPO_PUSH in task_plan.allowed_capabilities
                and Capability.GITHUB_PR in task_plan.allowed_capabilities
            ):
                await self.notifier.post_thread_update(
                    envelope.channel_id,
                    envelope.thread_ts,
                    f"Checks passed. Pushing `{task_plan.target_branch}` and creating the PR against `{base_branch}`.",
                )
                await push_branch(repo.local_path, repo.git_remote, task_plan.target_branch)
                latest_commit = await get_latest_commit(repo.local_path)
                pr = await self.github.create_pull_request(
                    github_repo=repo.github_repo,
                    title=latest_commit["subject"] or truncate(task_plan.goal, 70),
                    body=f"Automated by the Slack + OpenClaw workflow.\n\nRequest:\n{task_plan.goal}\n\nRequest ID: {request.request_id}",
                    head=task_plan.target_branch,
                    base=base_branch,
                )
                pr_url = pr.url
                self.db.record_pr(run.run_id, repo.repo_id, pr.url, pr.number, task_plan.target_branch, base_branch)

            if task_plan.linear_ticket_id and self.linear.enabled:
                # Use the internal UUID for commenting, fall back to identifier
                linear_id = task_plan.linear_internal_id or task_plan.linear_ticket_id
                try:
                    await self.linear.create_comment(
                        linear_id,
                        self._build_linear_comment(repo.repo_id, task_plan, commit_sha, pr_url, check_results),
                    )
                except Exception as exc:
                    log_error("workflow-orchestrator", "Failed to comment on Linear ticket", exc)

            self.db.update_task_run(
                run.run_id, WorkflowState.COMPLETED,
                result_ref=pr_url or task_plan.target_branch,
                output_json={"commit_sha": commit_sha, "checks": check_results, "pr_url": pr_url, "branch": task_plan.target_branch},
                completed_at=format_iso_now(),
            )
            self.db.update_workflow_request_state(request.request_id, WorkflowState.COMPLETED)

            checks_summary = ", ".join(
                f"{r['command']} ({'ok' if r['ok'] else 'failed'})" for r in check_results
            ) if check_results else "none configured"

            summary_lines = [
                f"Completed repo task in `{repo.repo_id}`.",
                f"Branch: `{task_plan.target_branch}`",
                f"Commit: `{commit_sha}`" if commit_sha else "Commit: none",
                f"PR: {pr_url}" if pr_url else "PR: not created",
                f"Checks: {checks_summary}",
            ]
            await self.notifier.post_thread_update(envelope.channel_id, envelope.thread_ts, "\n".join(summary_lines))

        except Exception as error:
            self.db.update_workflow_request_state(request.request_id, WorkflowState.FAILED)
            self.db.update_task_run(
                run.run_id, WorkflowState.FAILED,
                output_json={"error": str(error)},
                completed_at=format_iso_now(),
            )
            await self.notifier.post_thread_update(
                envelope.channel_id, envelope.thread_ts,
                f"Task execution failed: {error}",
            )

    def _store_assistant_reply(self, envelope: SlackEventEnvelope, reply_text: str) -> None:
        """Store the assistant's reply in slack_events so thread context has both sides."""
        reply_envelope = SlackEventEnvelope(
            event_id=f"{envelope.event_id}-reply",
            user_id=config.owner_slack_user_id,
            channel_id=envelope.channel_id,
            thread_ts=envelope.thread_ts,
            message_ts=format_iso_now(),
            text=reply_text,
            attachments=[],
            raw_event={},
        )
        try:
            self.db.insert_slack_event(reply_envelope)
        except Exception:
            pass  # Duplicate or DB error — non-critical

    async def _resolve_linear_issue(self, text: str) -> LinearIssue | None:
        if not self.linear.enabled:
            return None
        match = LINEAR_TICKET_RE.search(text.upper())
        if not match:
            return None
        return await self.linear.get_issue(match.group(1))

    def _build_effective_text(self, text: str, linear_issue: LinearIssue | None) -> str:
        if not linear_issue:
            return text
        description = linear_issue.description or ""
        return (
            f"{text}\n\n"
            f"Linear ticket: {linear_issue.identifier}\n"
            f"Title: {linear_issue.title}\n"
            f"Description:\n{description}\n"
        )

    def _build_linear_comment(
        self,
        repo_id: str,
        task_plan: TaskPlan,
        commit_sha: str | None,
        pr_url: str | None,
        check_results: list[dict[str, object]],
    ) -> str:
        checks_summary = "\n".join(
            f"- `{result['command']}`: {'OK' if result['ok'] else 'FAILED'}"
            for result in check_results
        ) or "- No checks configured"
        lines = [
            "## OpenClaw task update",
            f"- Repo: `{repo_id}`",
            f"- Branch: `{task_plan.target_branch}`",
            f"- Commit: `{commit_sha}`" if commit_sha else "- Commit: none",
            f"- PR: {pr_url}" if pr_url else "- PR: not created",
            "",
            "### Checks",
            checks_summary,
        ]
        return "\n".join(lines)

    async def _handle_linear_query(self, text: str) -> str | None:
        if not self.linear.enabled:
            return None

        lower = text.lower()
        ticket_match = LINEAR_TICKET_RE.search(text.upper())
        if ticket_match and any(
            phrase in lower for phrase in ("what is", "summarize", "summary", "status", "specific ticket", "about")
        ):
            issue = await self.linear.get_issue(ticket_match.group(1))
            return self._format_linear_issue(issue)

        assigned_query = any(
            phrase in lower
            for phrase in (
                "assigned to me",
                "assigned to ",
                "my assigned tickets",
                "my tickets",
                "open linear issues",
                "tickets are assigned",
                "tickets assigned",
            )
        )
        if assigned_query:
            email_match = re.search(r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", text)
            include_completed = any(phrase in lower for phrase in ("all tickets", "all issues", "completed", "done"))
            limit_match = re.search(r"\b(\d+)\s*(?:,|or)?\s*(\d+)?\s+tickets?\b", lower)
            limit = 10
            if limit_match:
                numbers = [int(value) for value in limit_match.groups() if value]
                if numbers:
                    limit = max(numbers)
            else:
                single_limit_match = re.search(r"\b(?:top|show|list|tell me)\s+(\d+)\b", lower)
                if single_limit_match:
                    limit = int(single_limit_match.group(1))
            limit = max(1, min(limit, 10))
            issues = await self.linear.list_assigned_issues(
                email=email_match.group(1) if email_match else None,
                include_completed=include_completed,
                limit=limit,
            )
            target_email = email_match.group(1) if email_match else (await self.linear.get_viewer()).email
            return self._format_linear_issue_list(target_email or "the user", issues, include_completed)

        if ticket_match:
            issue = await self.linear.get_issue(ticket_match.group(1))
            return self._format_linear_issue(issue)

        return None

    def _format_linear_issue(self, issue: LinearIssue) -> str:
        description = (issue.description or "").strip().replace("\r", "")
        if len(description) > 400:
            description = truncate(description, 400)
        parts = [
            f"{issue.identifier}: {issue.title}",
            f"Status: {issue.state_name or 'Unknown'}",
        ]
        if issue.assignee_email:
            parts.append(f"Assignee: {issue.assignee_email}")
        if issue.project_name:
            parts.append(f"Project: {issue.project_name}")
        if issue.url:
            parts.append(f"Link: {issue.url}")
        if description:
            parts.append(f"Summary: {description}")
        return "\n".join(parts)

    def _format_linear_issue_list(
        self, target_email: str, issues: list[LinearIssue], include_completed: bool
    ) -> str:
        if not issues:
            scope = "all" if include_completed else "open"
            return f"I couldn't find any {scope} Linear tickets assigned to {target_email}."

        lines = [f"Linear tickets assigned to {target_email}:"]
        for issue in issues[:10]:
            status = issue.state_name or "Unknown"
            lines.append(f"- {issue.identifier} [{status}] {issue.title}")
        if not include_completed:
            lines.append("Showing open/non-completed tickets.")
        return "\n".join(lines)

    def _is_pr_followup_request(self, text: str, capabilities: list[Capability]) -> bool:
        lower = text.lower()
        pr_language = any(phrase in lower for phrase in ("create pr", "open pr", "create a pr", "open a pr", "pull request"))
        return pr_language and Capability.REPO_EDIT not in capabilities

    async def _handle_pr_followup(
        self,
        request: WorkflowRequest,
        envelope: SlackEventEnvelope,
        repo: RepoRegistryEntry,
        repo_state,
    ) -> None:
        base_branch = repo.staging_branch or repo.default_branch
        if repo_state.branch in {base_branch, repo.default_branch, "main", "staging"}:
            self.db.update_workflow_request_state(request.request_id, WorkflowState.FAILED)
            await self.notifier.post_thread_update(
                envelope.channel_id,
                envelope.thread_ts,
                f"I can create a PR once the work is on a feature branch. `{repo.repo_id}` is currently on `{repo_state.branch}`.",
            )
            return
        if not repo.github_repo:
            self.db.update_workflow_request_state(request.request_id, WorkflowState.FAILED)
            await self.notifier.post_thread_update(
                envelope.channel_id,
                envelope.thread_ts,
                f"`{repo.repo_id}` is missing GitHub repo configuration, so I can't open a PR.",
            )
            return

        self.db.update_workflow_request_state(request.request_id, WorkflowState.VERIFYING)
        await self.notifier.post_thread_update(
            envelope.channel_id,
            envelope.thread_ts,
            f"Re-checking `{repo.repo_id}` on `{repo_state.branch}` before creating the PR.",
        )

        verification_commands = resolve_verification_commands(repo.local_path, repo.checks)
        check_results = await run_repo_checks(repo.local_path, verification_commands)
        failing_check = next((r for r in check_results if not r["ok"]), None)
        if failing_check:
            self.db.update_workflow_request_state(request.request_id, WorkflowState.FAILED)
            await self.notifier.post_thread_update(
                envelope.channel_id,
                envelope.thread_ts,
                f"PR creation stopped because `{failing_check['command']}` failed.\n\n{truncate(str(failing_check['output']), 1200)}",
            )
            return

        await self.notifier.post_thread_update(
            envelope.channel_id,
            envelope.thread_ts,
            f"Checks passed. Pushing `{repo_state.branch}` and opening the PR now.",
        )
        await push_branch(repo.local_path, repo.git_remote, repo_state.branch)
        latest_commit = await get_latest_commit(repo.local_path)
        pr = await self.github.create_pull_request(
            github_repo=repo.github_repo,
            title=latest_commit["subject"],
            body=f"Automated PR creation from Slack request.\n\nRequest:\n{request.raw_text}\n\nRequest ID: {request.request_id}",
            head=repo_state.branch,
            base=base_branch,
        )
        self.db.update_workflow_request_state(request.request_id, WorkflowState.COMPLETED)
        await self.notifier.post_thread_update(
            envelope.channel_id,
            envelope.thread_ts,
            f"PR created for `{repo.repo_id}`.\nBranch: `{repo_state.branch}`\nPR: {pr.url}",
        )

    def _validate_task_scope(self, goal: str, changed_files: list[str]) -> str | None:
        lower_goal = goal.lower()
        if not re.search(r"\b(readme|documentation|docs?)\b", lower_goal):
            return None

        allowed_prefixes = ("docs/",)
        allowed_suffixes = (".md", ".mdx")
        disallowed = [
            path
            for path in changed_files
            if not path.startswith(allowed_prefixes)
            and not path.endswith(allowed_suffixes)
        ]
        disallowed.extend(path for path in changed_files if ".bak." in path)
        disallowed = sorted(dict.fromkeys(disallowed))
        if not disallowed:
            return None

        files = ", ".join(f"`{path}`" for path in disallowed[:8])
        return (
            "This task looked like a README/docs-only change, but unrelated files were modified: "
            f"{files}. I stopped here instead of treating that as a valid result."
        )


async def start_workflow_orchestrator() -> None:
    import uvicorn

    orchestrator = WorkflowOrchestrator()
    app = orchestrator.build_app()
    server_config = uvicorn.Config(app, host="127.0.0.1", port=config.workflow_port, log_level="info")
    server = uvicorn.Server(server_config)
    log("workflow-orchestrator", f"Listening on http://127.0.0.1:{config.workflow_port}")
    await server.serve()
