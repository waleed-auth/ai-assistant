from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class SlackAttachment(BaseModel):
    id: str | None = None
    name: str | None = None
    mimetype: str | None = None
    url_private: str | None = None
    permalink: str | None = None


class SlackEventEnvelope(BaseModel):
    event_id: str
    user_id: str
    channel_id: str
    thread_ts: str
    message_ts: str
    text: str
    attachments: list[SlackAttachment] = Field(default_factory=list)
    raw_event: Any = None


class WorkflowKind(str, Enum):
    QUERY = "query"
    TASK = "task"
    CREATE_TICKET = "create-ticket"
    CLARIFICATION_NEEDED = "clarification-needed"


class WorkflowState(str, Enum):
    RECEIVED = "received"
    ANALYZING = "analyzing"
    NEEDS_APPROVAL = "needs-approval"
    EXECUTING = "executing"
    VERIFYING = "verifying"
    COMPLETED = "completed"
    FAILED = "failed"


class RiskLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class Capability(str, Enum):
    REPO_READ = "repo.read"
    REPO_EDIT = "repo.edit"
    REPO_BRANCH = "repo.branch"
    REPO_TEST = "repo.test"
    REPO_COMMIT = "repo.commit"
    REPO_PUSH = "repo.push"
    GITHUB_PR = "github.pr"
    GIT_DESTRUCTIVE = "git.destructive"


class WorkflowRequest(BaseModel):
    request_id: str
    event_id: str
    kind: WorkflowKind
    repo_id: str | None = None
    thread_context: list[str] = Field(default_factory=list)
    user_context_refs: list[str] = Field(default_factory=list)
    risk_level: RiskLevel
    raw_text: str
    state: WorkflowState
    policy_json: dict[str, Any] = Field(default_factory=dict)


class TaskPlan(BaseModel):
    goal: str
    repo_id: str
    target_branch: str
    allowed_capabilities: list[Capability]
    needs_approval: bool
    done_criteria: list[str]
    linear_ticket_id: str | None = None
    linear_ticket_title: str | None = None
    linear_ticket_url: str | None = None
    linear_internal_id: str | None = None  # UUID for API calls (create_comment)


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


class ApprovalTicket(BaseModel):
    approval_id: str
    request_id: str
    channel_id: str
    thread_ts: str
    reason: str
    expires_at: str
    status: ApprovalStatus
    message_ts: str | None = None


class TaskRun(BaseModel):
    run_id: str
    request_id: str
    state: WorkflowState
    openclaw_session_id: str | None = None
    started_at: str
    completed_at: str | None = None
    result_ref: str | None = None


class RepoRegistryEntry(BaseModel):
    repo_id: str
    display_name: str
    local_path: str
    git_remote: str = "origin"
    default_branch: str = "main"
    staging_branch: str = "staging"
    github_repo: str | None = None
    enabled: bool = True
    checks: list[str] = Field(default_factory=list)


class ObservationRecord(BaseModel):
    timestamp: str
    app_name: str
    window_title: str | None = None
    url: str | None = None
    ocr_text: str | None = None
    event_type: str
    summary_text: str | None = None
    screenshot_path: str | None = None
    source: str = "unknown"
