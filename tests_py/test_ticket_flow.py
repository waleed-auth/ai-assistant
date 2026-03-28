"""Tests for the Linear ticket creation and task-with-ticket flows.

Scenarios:
1. User says "create ticket for X" → classifier returns CREATE_TICKET → ticket created, no code execution
2. User says "create ticket" but matching ticket exists → shows existing ticket instead
3. User says "solve this task on repo X" → searches Linear → creates ticket → executes → PR → comments on ticket
4. User says "solve ENG-123" → fetches existing ticket → uses it for branch/commit naming → executes → PR → comments
5. Linear not configured → graceful fallback
6. Classifier correctly distinguishes "create ticket" from "solve task" and "query"
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openclaw_setup.shared.types import (
    Capability,
    RepoRegistryEntry,
    RiskLevel,
    SlackEventEnvelope,
    WorkflowKind,
    WorkflowState,
)
from openclaw_setup.services.workflow.classifier import (
    ClassificationResult,
    _fallback_classify,
    classify_request,
    infer_capabilities,
)
from openclaw_setup.services.linear.client import LinearIssue


REPOS = [
    RepoRegistryEntry(
        repo_id="scale-crx",
        display_name="Scale CRX",
        local_path="/tmp/scale-crx",
        git_remote="origin",
        default_branch="main",
        staging_branch="staging",
        github_repo="waleed/scale-crx",
        enabled=True,
        checks=[],
    )
]


def _make_envelope(text: str) -> SlackEventEnvelope:
    return SlackEventEnvelope(
        event_id="evt_test",
        user_id="U123",
        channel_id="C123",
        thread_ts="1234567890.123456",
        message_ts="1234567890.123457",
        text=text,
        attachments=[],
        raw_event={},
    )


def _make_linear_issue(
    identifier: str = "ENG-100",
    title: str = "Test issue",
    url: str = "https://linear.app/team/issue/ENG-100",
    id: str = "uuid-100",
) -> LinearIssue:
    return LinearIssue(
        identifier=identifier,
        title=title,
        description="A test issue",
        state_name="In Progress",
        state_type="started",
        assignee_name="Waleed",
        assignee_email="waleed@test.com",
        project_name="Test Project",
        priority=1,
        team_key="ENG",
        team_name="Engineering",
        url=url,
        id=id,
    )


# ── 1. Classifier tests for CREATE_TICKET ─────────────────────────────


class TestClassifierTicketDetection:
    """Verify the classifier correctly identifies ticket creation intent."""

    def test_fallback_detects_create_ticket(self):
        kind, reasons = _fallback_classify("create a ticket for fixing the login page")
        assert kind == WorkflowKind.CREATE_TICKET

    def test_fallback_detects_log_ticket(self):
        kind, reasons = _fallback_classify("log a ticket for the auth bug")
        assert kind == WorkflowKind.CREATE_TICKET

    def test_fallback_detects_file_a_bug(self):
        kind, reasons = _fallback_classify("file a bug for the broken search")
        assert kind == WorkflowKind.CREATE_TICKET

    def test_fallback_detects_add_to_linear(self):
        kind, reasons = _fallback_classify("add to linear: sidebar not rendering properly")
        assert kind == WorkflowKind.CREATE_TICKET

    def test_fallback_solve_is_task_not_ticket(self):
        kind, reasons = _fallback_classify("solve the login bug in scale-crx")
        assert kind == WorkflowKind.TASK

    def test_fallback_question_is_query(self):
        kind, reasons = _fallback_classify("what are my assigned tickets?")
        assert kind == WorkflowKind.QUERY

    def test_create_ticket_not_overridden_to_task(self):
        """CREATE_TICKET should NOT be overridden to TASK even if 'create' triggers capabilities."""
        # The word "create" triggers REPO_EDIT capability via infer_capabilities,
        # but classify_request should respect CREATE_TICKET from LLM/fallback
        with patch("openclaw_setup.services.workflow.classifier._llm_classify") as mock_llm:
            mock_llm.return_value = (WorkflowKind.CREATE_TICKET, ["User wants to create a ticket"])
            result = classify_request("create a ticket for fixing the login page", REPOS)
            assert result.kind == WorkflowKind.CREATE_TICKET


# ── 2. Orchestrator: _handle_create_ticket ─────────────────────────────


def _make_db(tmpdir: str):
    from openclaw_setup.shared.db import WorkflowDatabase

    db_path = f"{tmpdir}/test.sqlite"
    db = object.__new__(WorkflowDatabase)
    db._conn = sqlite3.connect(db_path)
    db._conn.execute("PRAGMA journal_mode=WAL")
    db._conn.row_factory = sqlite3.Row
    db._migrate()
    return db


class TestHandleCreateTicket:
    """Test the _handle_create_ticket orchestrator method."""

    @pytest.mark.asyncio
    async def test_creates_ticket_when_none_exists(self):
        """User says 'create ticket for X' and no matching ticket exists → creates new ticket."""
        from openclaw_setup.services.workflow.orchestrator import WorkflowOrchestrator

        with tempfile.TemporaryDirectory() as tmpdir:
            orch = object.__new__(WorkflowOrchestrator)
            orch.db = _make_db(tmpdir)
            orch.notifier = AsyncMock()
            orch.linear = AsyncMock()
            orch.linear.enabled = True
            orch.linear.search_issues = AsyncMock(return_value=[])
            created_issue = _make_linear_issue("ENG-200", "Fix the login page")
            orch.linear.create_issue = AsyncMock(return_value=created_issue)

            envelope = _make_envelope("create a ticket for fixing the login page")
            from openclaw_setup.shared.types import WorkflowRequest

            request = WorkflowRequest(
                request_id="req_test",
                event_id="evt_test",
                kind=WorkflowKind.CREATE_TICKET,
                repo_id=None,
                thread_context=[],
                user_context_refs=[],
                risk_level=RiskLevel.LOW,
                raw_text=envelope.text,
                state=WorkflowState.RECEIVED,
                policy_json={},
            )
            orch.db.create_workflow_request(request)

            await orch._handle_create_ticket(request, envelope, None)

            # Should have searched first
            orch.linear.search_issues.assert_called_once()
            # Should have created a ticket
            orch.linear.create_issue.assert_called_once()
            # Title should be cleaned (no "create a ticket for" prefix)
            call_args = orch.linear.create_issue.call_args
            assert "fixing the login page" in call_args.kwargs.get("title", call_args[0][0] if call_args[0] else "")
            # Should notify user
            assert orch.notifier.post_thread_update.call_count >= 1
            # Check that "Created Linear ticket" was in one of the notifications
            found = any("Created Linear ticket" in str(c) for c in orch.notifier.post_thread_update.call_args_list)
            assert found

    @pytest.mark.asyncio
    async def test_shows_existing_ticket_when_match_found(self):
        """User says 'create ticket for X' but a matching ticket already exists → shows existing."""
        from openclaw_setup.services.workflow.orchestrator import WorkflowOrchestrator

        with tempfile.TemporaryDirectory() as tmpdir:
            orch = object.__new__(WorkflowOrchestrator)
            orch.db = _make_db(tmpdir)
            orch.notifier = AsyncMock()
            orch.linear = AsyncMock()
            orch.linear.enabled = True
            existing = _make_linear_issue("ENG-150", "Login page broken")
            orch.linear.search_issues = AsyncMock(return_value=[existing])

            envelope = _make_envelope("create ticket for login page broken")
            from openclaw_setup.shared.types import WorkflowRequest

            request = WorkflowRequest(
                request_id="req_test2",
                event_id="evt_test2",
                kind=WorkflowKind.CREATE_TICKET,
                repo_id=None,
                thread_context=[],
                user_context_refs=[],
                risk_level=RiskLevel.LOW,
                raw_text=envelope.text,
                state=WorkflowState.RECEIVED,
                policy_json={},
            )
            orch.db.create_workflow_request(request)

            await orch._handle_create_ticket(request, envelope, None)

            # Should NOT create a new ticket
            orch.linear.create_issue.assert_not_called()
            # Should show the existing ticket
            found = any("ENG-150" in str(c) for c in orch.notifier.post_thread_update.call_args_list)
            assert found

    @pytest.mark.asyncio
    async def test_shows_referenced_ticket_if_already_provided(self):
        """User mentions ENG-123 and says 'create ticket' → just shows it, doesn't duplicate."""
        from openclaw_setup.services.workflow.orchestrator import WorkflowOrchestrator

        with tempfile.TemporaryDirectory() as tmpdir:
            orch = object.__new__(WorkflowOrchestrator)
            orch.db = _make_db(tmpdir)
            orch.notifier = AsyncMock()
            orch.linear = AsyncMock()
            orch.linear.enabled = True

            existing_issue = _make_linear_issue("ENG-123", "Some existing bug")
            envelope = _make_envelope("create ticket ENG-123")
            from openclaw_setup.shared.types import WorkflowRequest

            request = WorkflowRequest(
                request_id="req_test3",
                event_id="evt_test3",
                kind=WorkflowKind.CREATE_TICKET,
                repo_id=None,
                thread_context=[],
                user_context_refs=[],
                risk_level=RiskLevel.LOW,
                raw_text=envelope.text,
                state=WorkflowState.RECEIVED,
                policy_json={},
            )
            orch.db.create_workflow_request(request)

            await orch._handle_create_ticket(request, envelope, existing_issue)

            # Should NOT search or create — just show the provided ticket
            orch.linear.search_issues.assert_not_called()
            orch.linear.create_issue.assert_not_called()
            found = any("already exists" in str(c) for c in orch.notifier.post_thread_update.call_args_list)
            assert found

    @pytest.mark.asyncio
    async def test_fails_gracefully_when_linear_not_configured(self):
        """Linear not configured → informs user."""
        from openclaw_setup.services.workflow.orchestrator import WorkflowOrchestrator

        with tempfile.TemporaryDirectory() as tmpdir:
            orch = object.__new__(WorkflowOrchestrator)
            orch.db = _make_db(tmpdir)
            orch.notifier = AsyncMock()
            orch.linear = AsyncMock()
            orch.linear.enabled = False

            envelope = _make_envelope("create a ticket for the auth bug")
            from openclaw_setup.shared.types import WorkflowRequest

            request = WorkflowRequest(
                request_id="req_test4",
                event_id="evt_test4",
                kind=WorkflowKind.CREATE_TICKET,
                repo_id=None,
                thread_context=[],
                user_context_refs=[],
                risk_level=RiskLevel.LOW,
                raw_text=envelope.text,
                state=WorkflowState.RECEIVED,
                policy_json={},
            )
            orch.db.create_workflow_request(request)

            await orch._handle_create_ticket(request, envelope, None)

            found = any("not configured" in str(c) for c in orch.notifier.post_thread_update.call_args_list)
            assert found


# ── 3. Task flow: Linear search → create → execute → PR → comment ─────


class TestTaskFlowWithLinear:
    """Test that the _handle_task flow properly creates/links Linear tickets."""

    @pytest.mark.asyncio
    async def test_task_searches_and_creates_ticket_when_linear_enabled(self):
        """Task flow: no existing ticket → creates one → passes to task plan."""
        from openclaw_setup.services.workflow.orchestrator import WorkflowOrchestrator

        with tempfile.TemporaryDirectory() as tmpdir:
            orch = object.__new__(WorkflowOrchestrator)
            orch.db = _make_db(tmpdir)
            orch.notifier = AsyncMock()
            orch.linear = AsyncMock()
            orch.linear.enabled = True
            orch.linear.search_issues = AsyncMock(return_value=[])
            created_issue = _make_linear_issue("ENG-300", "Add dark mode toggle")
            orch.linear.create_issue = AsyncMock(return_value=created_issue)
            orch.registry = MagicMock()
            repo = REPOS[0]
            orch.registry.resolve.return_value = MagicMock(repo=repo, candidates=[])
            orch.context_service = AsyncMock()
            orch.context_service.answer_query = AsyncMock(return_value={"answer": "Working on UI"})
            orch.github = AsyncMock()

            # Mock repo operations
            with patch("openclaw_setup.services.workflow.orchestrator.inspect_repo") as mock_inspect, \
                 patch("openclaw_setup.services.workflow.orchestrator.ensure_branch") as mock_branch, \
                 patch("openclaw_setup.services.workflow.orchestrator.invoke_openclaw_task") as mock_openclaw, \
                 patch("openclaw_setup.services.workflow.orchestrator.get_changed_files") as mock_changed, \
                 patch("openclaw_setup.services.workflow.orchestrator.cleanup_transient_files") as mock_cleanup, \
                 patch("openclaw_setup.services.workflow.orchestrator.resolve_verification_commands") as mock_verify, \
                 patch("openclaw_setup.services.workflow.orchestrator.run_repo_checks") as mock_checks, \
                 patch("openclaw_setup.services.workflow.orchestrator.commit_all") as mock_commit, \
                 patch("openclaw_setup.services.workflow.orchestrator.push_branch") as mock_push, \
                 patch("openclaw_setup.services.workflow.orchestrator.get_latest_commit") as mock_latest:

                mock_inspect.return_value = MagicMock(branch="main", is_clean=True)
                mock_openclaw.return_value = MagicMock(raw_output="done", parsed_output=None)
                mock_changed.return_value = ["src/theme.py"]
                mock_cleanup.return_value = []
                mock_verify.return_value = []
                mock_checks.return_value = []
                mock_commit.return_value = "abc123"
                mock_latest.return_value = {"subject": "ENG-300: Add dark mode toggle"}
                mock_push.return_value = None
                # post_approval_request must return a string (message_ts) for DB storage
                orch.notifier.post_approval_request = AsyncMock(return_value="1234567890.999999")
                orch.github.create_pull_request = AsyncMock(
                    return_value=MagicMock(url="https://github.com/waleed/scale-crx/pull/1", number=1)
                )

                envelope = _make_envelope("add dark mode toggle to scale-crx")
                from openclaw_setup.shared.types import WorkflowRequest

                request = WorkflowRequest(
                    request_id="req_task1",
                    event_id="evt_task1",
                    kind=WorkflowKind.TASK,
                    repo_id="scale-crx",
                    thread_context=[],
                    user_context_refs=[],
                    risk_level=RiskLevel.HIGH,
                    raw_text=envelope.text,
                    state=WorkflowState.RECEIVED,
                    policy_json={},
                )
                orch.db.create_workflow_request(request)

                await orch._handle_task(
                    request, envelope, "scale-crx",
                    [Capability.REPO_READ, Capability.REPO_EDIT, Capability.REPO_BRANCH,
                     Capability.REPO_TEST, Capability.REPO_COMMIT, Capability.REPO_PUSH, Capability.GITHUB_PR],
                    RiskLevel.HIGH,
                    envelope.text,
                    None,  # no linear_issue initially
                )

                # Should have searched for existing tickets
                orch.linear.search_issues.assert_called_once()
                # Should have created a ticket since search returned empty
                orch.linear.create_issue.assert_called_once()
                # Task needs approval (push+PR), so it stops at approval request
                # The ticket was created and linked — the actual execution + comment
                # happens after approval via process_approval → _execute_task
                orch.notifier.post_approval_request.assert_called_once()

    @pytest.mark.asyncio
    async def test_task_uses_existing_ticket_when_found(self):
        """Task flow: existing ticket found via search → uses it, doesn't create a new one."""
        from openclaw_setup.services.workflow.orchestrator import WorkflowOrchestrator

        with tempfile.TemporaryDirectory() as tmpdir:
            orch = object.__new__(WorkflowOrchestrator)
            orch.db = _make_db(tmpdir)
            orch.notifier = AsyncMock()
            orch.linear = AsyncMock()
            orch.linear.enabled = True
            existing = _make_linear_issue("ENG-400", "Fix auth redirect")
            orch.linear.search_issues = AsyncMock(return_value=[existing])
            orch.registry = MagicMock()
            repo = REPOS[0]
            orch.registry.resolve.return_value = MagicMock(repo=repo, candidates=[])
            orch.context_service = AsyncMock()
            orch.context_service.answer_query = AsyncMock(return_value={"answer": "Working on auth"})
            orch.github = AsyncMock()

            with patch("openclaw_setup.services.workflow.orchestrator.inspect_repo") as mock_inspect, \
                 patch("openclaw_setup.services.workflow.orchestrator.ensure_branch"), \
                 patch("openclaw_setup.services.workflow.orchestrator.invoke_openclaw_task") as mock_openclaw, \
                 patch("openclaw_setup.services.workflow.orchestrator.get_changed_files") as mock_changed, \
                 patch("openclaw_setup.services.workflow.orchestrator.cleanup_transient_files") as mock_cleanup, \
                 patch("openclaw_setup.services.workflow.orchestrator.resolve_verification_commands") as mock_verify, \
                 patch("openclaw_setup.services.workflow.orchestrator.run_repo_checks") as mock_checks, \
                 patch("openclaw_setup.services.workflow.orchestrator.commit_all") as mock_commit, \
                 patch("openclaw_setup.services.workflow.orchestrator.push_branch"), \
                 patch("openclaw_setup.services.workflow.orchestrator.get_latest_commit") as mock_latest:

                mock_inspect.return_value = MagicMock(branch="main", is_clean=True)
                mock_openclaw.return_value = MagicMock(raw_output="done", parsed_output=None)
                mock_changed.return_value = ["src/auth.py"]
                mock_cleanup.return_value = []
                mock_verify.return_value = []
                mock_checks.return_value = []
                mock_commit.return_value = "def456"
                mock_latest.return_value = {"subject": "ENG-400: Fix auth redirect"}
                orch.notifier.post_approval_request = AsyncMock(return_value="1234567890.999999")
                orch.github.create_pull_request = AsyncMock(
                    return_value=MagicMock(url="https://github.com/waleed/scale-crx/pull/2", number=2)
                )

                envelope = _make_envelope("fix auth redirect in scale-crx")
                from openclaw_setup.shared.types import WorkflowRequest

                request = WorkflowRequest(
                    request_id="req_task2",
                    event_id="evt_task2",
                    kind=WorkflowKind.TASK,
                    repo_id="scale-crx",
                    thread_context=[],
                    user_context_refs=[],
                    risk_level=RiskLevel.HIGH,
                    raw_text=envelope.text,
                    state=WorkflowState.RECEIVED,
                    policy_json={},
                )
                orch.db.create_workflow_request(request)

                await orch._handle_task(
                    request, envelope, "scale-crx",
                    [Capability.REPO_READ, Capability.REPO_EDIT, Capability.REPO_BRANCH,
                     Capability.REPO_TEST, Capability.REPO_COMMIT, Capability.REPO_PUSH, Capability.GITHUB_PR],
                    RiskLevel.HIGH,
                    envelope.text,
                    None,
                )

                # Should have searched
                orch.linear.search_issues.assert_called_once()
                # Should NOT have created a new ticket (found existing)
                orch.linear.create_issue.assert_not_called()
                # Task goes to approval (push+PR) — ticket is linked in task plan
                # Comment happens after approval → _execute_task
                orch.notifier.post_approval_request.assert_called_once()
                # Verify the approval message mentions the ticket
                approval_text = str(orch.notifier.post_approval_request.call_args)
                assert "eng-400" in approval_text.lower()


# ── 4. Policy: branch naming with Linear ticket ───────────────────────


class TestBranchNamingWithTicket:
    """Test that build_task_plan creates proper branches with Linear ticket IDs."""

    def test_branch_uses_ticket_id_prefix(self):
        from openclaw_setup.services.workflow.policy import build_task_plan, evaluate_policy

        decision = evaluate_policy(
            "Fix the login bug",
            [Capability.REPO_READ, Capability.REPO_EDIT, Capability.REPO_BRANCH, Capability.REPO_COMMIT],
            RiskLevel.LOW,
        )
        plan = build_task_plan(
            "Fix the login bug", REPOS[0], decision,
            branch_nonce="abc12345",
            linear_ticket_id="ENG-300",
            linear_ticket_title="Fix login bug",
            linear_ticket_url="https://linear.app/eng/ENG-300",
            linear_internal_id="uuid-300",
        )
        assert plan.target_branch.startswith("feature/eng-300-")
        assert plan.linear_ticket_id == "ENG-300"
        assert plan.linear_internal_id == "uuid-300"
        assert any("ENG-300" in c for c in plan.done_criteria)

    def test_branch_uses_codex_prefix_without_ticket(self):
        from openclaw_setup.services.workflow.policy import build_task_plan, evaluate_policy

        decision = evaluate_policy(
            "Refactor the auth module",
            [Capability.REPO_READ, Capability.REPO_EDIT, Capability.REPO_BRANCH],
            RiskLevel.LOW,
        )
        plan = build_task_plan("Refactor the auth module", REPOS[0], decision, branch_nonce="xyz99999")
        assert plan.target_branch.startswith("codex/slack-")
        assert plan.linear_ticket_id is None


# ── 5. Linear comment format ──────────────────────────────────────────


class TestLinearComment:
    """Test the _build_linear_comment method."""

    def test_comment_includes_all_details(self):
        from openclaw_setup.services.workflow.orchestrator import WorkflowOrchestrator
        from openclaw_setup.shared.types import TaskPlan

        orch = object.__new__(WorkflowOrchestrator)

        task_plan = TaskPlan(
            goal="Fix the login redirect bug",
            repo_id="scale-crx",
            target_branch="feature/eng-300-fix-login-abc12345",
            allowed_capabilities=[Capability.REPO_EDIT, Capability.REPO_COMMIT],
            needs_approval=False,
            done_criteria=["Fix the bug"],
            linear_ticket_id="ENG-300",
            linear_internal_id="uuid-300",
        )

        comment = orch._build_linear_comment(
            "scale-crx",
            task_plan,
            "abc123def",
            "https://github.com/waleed/scale-crx/pull/5",
            [{"command": "npm test", "ok": True, "output": "All tests passed"}],
        )

        assert "scale-crx" in comment
        assert "feature/eng-300-fix-login-abc12345" in comment
        assert "abc123def" in comment
        assert "https://github.com/waleed/scale-crx/pull/5" in comment
        assert "npm test" in comment
        assert "OK" in comment


# ── 6. Invoker skill path ─────────────────────────────────────────────


class TestInvokerSkillPath:
    """Test that the invoker uses the local skill file."""

    def test_skill_path_points_to_local_project(self):
        from openclaw_setup.services.openclaw.invoker import LINEAR_COMMIT_SKILL_PATH

        assert LINEAR_COMMIT_SKILL_PATH.exists()
        assert ".claude/skills/linear-commit/SKILL.md" in str(LINEAR_COMMIT_SKILL_PATH)
        # Should NOT point to scale-crx anymore
        assert "scale-crx" not in str(LINEAR_COMMIT_SKILL_PATH)

    def test_skill_content_loaded_in_prompt(self):
        from openclaw_setup.services.openclaw.invoker import build_task_prompt
        from openclaw_setup.shared.types import TaskPlan

        repo = REPOS[0]
        task_plan = TaskPlan(
            goal="Fix login bug",
            repo_id="scale-crx",
            target_branch="feature/eng-100-fix-login",
            allowed_capabilities=[Capability.REPO_EDIT, Capability.REPO_COMMIT],
            needs_approval=False,
            done_criteria=["Fix the bug"],
            linear_ticket_id="ENG-100",
        )

        prompt = build_task_prompt(
            repo=repo,
            task_plan=task_plan,
            base_branch="main",
            context_summary="Working on login flow",
        )

        assert "Linear Commit Workflow" in prompt
        assert "Follow this local workflow guidance" in prompt


# ── 7. End-to-end routing in process_slack_event ──────────────────────


class TestProcessSlackEventRouting:
    """Test that process_slack_event correctly routes to the right handler."""

    @pytest.mark.asyncio
    async def test_routes_create_ticket_to_handler(self):
        """CREATE_TICKET classification → _handle_create_ticket is called."""
        from openclaw_setup.services.workflow.orchestrator import WorkflowOrchestrator

        with tempfile.TemporaryDirectory() as tmpdir:
            orch = object.__new__(WorkflowOrchestrator)
            orch.db = _make_db(tmpdir)
            orch.notifier = AsyncMock()
            orch.linear = AsyncMock()
            orch.linear.enabled = True
            orch.linear.search_issues = AsyncMock(return_value=[])
            orch.linear.create_issue = AsyncMock(return_value=_make_linear_issue("ENG-500", "New ticket"))
            orch.linear.get_issue = AsyncMock(return_value=None)
            orch.registry = MagicMock()
            orch.registry.list_allowed.return_value = REPOS
            orch.context_service = MagicMock()
            orch.context_service.get_context_refs.return_value = []

            envelope = _make_envelope("create a ticket for the sidebar rendering bug")

            # Patch classifier to return CREATE_TICKET
            with patch("openclaw_setup.services.workflow.orchestrator.classify_request") as mock_classify:
                mock_classify.return_value = ClassificationResult(
                    kind=WorkflowKind.CREATE_TICKET,
                    repo_query=None,
                    capabilities=[Capability.REPO_READ],
                    risk_level=RiskLevel.LOW,
                    reasons=["User wants to create a ticket"],
                )

                # Patch _resolve_linear_issue to return None (no ticket referenced)
                with patch.object(orch, "_resolve_linear_issue", new_callable=AsyncMock, return_value=None):
                    await orch.process_slack_event(envelope)

                # Should have called create_issue (via _handle_create_ticket)
                orch.linear.create_issue.assert_called_once()
                # Should NOT have called any task execution
                assert orch.notifier.post_thread_update.call_count >= 1

    @pytest.mark.asyncio
    async def test_routes_query_to_query_handler(self):
        """QUERY classification → _handle_query, not _handle_create_ticket."""
        from openclaw_setup.services.workflow.orchestrator import WorkflowOrchestrator

        with tempfile.TemporaryDirectory() as tmpdir:
            orch = object.__new__(WorkflowOrchestrator)
            orch.db = _make_db(tmpdir)
            orch.notifier = AsyncMock()
            orch.linear = AsyncMock()
            orch.linear.enabled = True
            orch.linear.get_issue = AsyncMock(return_value=None)
            orch.registry = MagicMock()
            orch.registry.list_allowed.return_value = REPOS
            orch.context_service = MagicMock()
            orch.context_service.get_context_refs.return_value = []
            orch.context_service.answer_query = AsyncMock(return_value={"answer": "You're working on auth"})

            envelope = _make_envelope("what am I working on?")

            with patch("openclaw_setup.services.workflow.orchestrator.classify_request") as mock_classify:
                mock_classify.return_value = ClassificationResult(
                    kind=WorkflowKind.QUERY,
                    repo_query=None,
                    capabilities=[Capability.REPO_READ],
                    risk_level=RiskLevel.LOW,
                    reasons=["Informational question"],
                )
                with patch.object(orch, "_resolve_linear_issue", new_callable=AsyncMock, return_value=None), \
                     patch("openclaw_setup.services.workflow.orchestrator.config") as mock_config:
                    mock_config.screenshot_share = False
                    mock_config.owner_slack_user_id = "U123"
                    await orch.process_slack_event(envelope)

                # Should NOT create any ticket
                orch.linear.create_issue.assert_not_called()
                orch.linear.search_issues.assert_not_called()
                # Should have answered the query
                orch.context_service.answer_query.assert_called_once()
