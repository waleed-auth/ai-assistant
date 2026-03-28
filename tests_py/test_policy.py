from openclaw_setup.services.workflow.policy import build_task_plan, evaluate_policy
from openclaw_setup.shared.types import Capability, RepoRegistryEntry, RiskLevel

REPO = RepoRegistryEntry(
    repo_id="scale-crx",
    display_name="Scale CRX",
    local_path="/tmp/scale-crx",
    git_remote="origin",
    default_branch="main",
    staging_branch="staging",
    github_repo="waleed/scale-crx",
    enabled=True,
    checks=["pnpm test"],
)


def test_auto_runs_safe_local_changes():
    decision = evaluate_policy(
        "Update the copy and run tests",
        [Capability.REPO_READ, Capability.REPO_EDIT, Capability.REPO_TEST],
        RiskLevel.LOW,
    )
    assert decision.needs_approval is False
    assert decision.risk_level == RiskLevel.LOW


def test_requires_approval_for_push_and_pr():
    decision = evaluate_policy(
        "Implement the fix, push it, and open a PR",
        [Capability.REPO_READ, Capability.REPO_EDIT, Capability.REPO_PUSH, Capability.GITHUB_PR],
        RiskLevel.HIGH,
    )
    assert decision.needs_approval is True
    assert "requires approval" in " ".join(decision.reasons)


def test_creates_codex_prefixed_task_branches():
    decision = evaluate_policy(
        "Fix the Slack approval flow",
        [Capability.REPO_READ, Capability.REPO_EDIT, Capability.REPO_BRANCH],
        RiskLevel.LOW,
    )
    plan = build_task_plan("Fix the Slack approval flow", REPO, decision, branch_nonce="abc12345")
    assert plan.target_branch == "codex/slack-fix-the-slack-approval-f-abc12345"
    assert plan.repo_id == "scale-crx"


def test_uses_linear_ticket_branch_when_ticket_present():
    decision = evaluate_policy(
        "Solve ENG-123 improve the readme format",
        [Capability.REPO_READ, Capability.REPO_EDIT, Capability.REPO_BRANCH, Capability.REPO_COMMIT],
        RiskLevel.LOW,
    )
    plan = build_task_plan("Solve ENG-123 improve the readme format", REPO, decision, branch_nonce="req12345")
    assert plan.target_branch == "feature/eng-123-solve-improve-the-readme-req12345"
    assert any("ENG-123" in item for item in plan.done_criteria)
