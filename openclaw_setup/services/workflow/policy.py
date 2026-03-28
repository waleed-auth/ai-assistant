from __future__ import annotations

import re
from dataclasses import dataclass, field

from ...shared.types import Capability, RepoRegistryEntry, RiskLevel, TaskPlan
from ...shared.utils import sha1, slugify

SAFE_AUTO_RUN: set[Capability] = {
    Capability.REPO_READ,
    Capability.REPO_EDIT,
    Capability.REPO_BRANCH,
    Capability.REPO_TEST,
    Capability.REPO_COMMIT,
}


LINEAR_TICKET_RE = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")


@dataclass
class PolicyDecision:
    allowed_capabilities: list[Capability]
    needs_approval: bool
    reasons: list[str] = field(default_factory=list)
    risk_level: RiskLevel = RiskLevel.LOW


def evaluate_policy(text: str, capabilities: list[Capability], initial_risk: RiskLevel) -> PolicyDecision:
    lower = text.lower()
    reasons: list[str] = []
    risk_level = initial_risk
    needs_approval = False

    for cap in capabilities:
        if cap not in SAFE_AUTO_RUN:
            needs_approval = True
            reasons.append(f"Capability {cap.value} requires approval.")

    if re.search(r"(refactor|multiple files|whole repo|migration|delete|remove)", lower):
        needs_approval = True
        risk_level = RiskLevel.HIGH
        reasons.append("Message suggests broad or risky changes.")

    if Capability.GIT_DESTRUCTIVE in capabilities:
        needs_approval = True
        risk_level = RiskLevel.HIGH
        reasons.append("Destructive git operations are never auto-run.")

    return PolicyDecision(
        allowed_capabilities=capabilities,
        needs_approval=needs_approval,
        reasons=reasons,
        risk_level=risk_level,
    )


def build_task_plan(
    text: str,
    repo: RepoRegistryEntry,
    decision: PolicyDecision,
    *,
    branch_nonce: str | None = None,
    linear_ticket_id: str | None = None,
    linear_ticket_title: str | None = None,
    linear_ticket_url: str | None = None,
    linear_internal_id: str | None = None,
) -> TaskPlan:
    match = LINEAR_TICKET_RE.search(text.upper())
    ticket_id = linear_ticket_id or (match.group(1) if match else None)
    cleaned_text = LINEAR_TICKET_RE.sub("", text).strip(" -:\n\t") or text
    slug = slugify(cleaned_text, 24)
    suffix = branch_nonce or sha1(text)[:8]
    target_branch = f"feature/{ticket_id.lower()}-{slug}-{suffix}" if ticket_id else f"codex/slack-{slug}-{suffix}"

    commit_note = (
        f"Create a local commit prefixed with {ticket_id}: when there are finished changes."
        if ticket_id and Capability.REPO_COMMIT in decision.allowed_capabilities
        else "Create a local commit when there are finished changes."
        if Capability.REPO_COMMIT in decision.allowed_capabilities
        else "Leave changes uncommitted unless the request explicitly allows commits."
    )
    pr_note = (
        "Prepare branch state for PR creation."
        if Capability.GITHUB_PR in decision.allowed_capabilities
        else "Do not create or publish a pull request."
    )

    return TaskPlan(
        goal=text.strip(),
        repo_id=repo.repo_id,
        target_branch=target_branch,
        allowed_capabilities=decision.allowed_capabilities,
        needs_approval=decision.needs_approval,
        linear_ticket_id=ticket_id,
        linear_ticket_title=linear_ticket_title,
        linear_ticket_url=linear_ticket_url,
        linear_internal_id=linear_internal_id,
        done_criteria=[
            "Apply the requested change only within the registered repo.",
            "Run configured repo checks when code changes are made.",
            "Keep documentation-only requests scoped to the requested docs/readme files only."
            if re.search(r"\b(readme|documentation|docs?)\b", text.lower())
            else "Avoid unrelated file changes unless the request explicitly requires them.",
            f"Follow the Linear ticket workflow for {ticket_id}." if ticket_id else "Use the repo's existing branch naming conventions when possible.",
            commit_note,
            pr_note,
        ],
    )
