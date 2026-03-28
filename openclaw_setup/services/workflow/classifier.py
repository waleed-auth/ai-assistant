from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from openai import OpenAI

from ...shared.config import config
from ...shared.logger import log_error
from ...shared.types import Capability, RepoRegistryEntry, RiskLevel, WorkflowKind


@dataclass
class ClassificationResult:
    kind: WorkflowKind
    repo_query: str | None
    capabilities: list[Capability]
    risk_level: RiskLevel
    reasons: list[str] = field(default_factory=list)


def infer_capabilities(text: str) -> list[Capability]:
    lower = text.lower()
    caps: list[Capability] = [Capability.REPO_READ]

    if re.search(r"(fix|update|change|edit|implement|refactor|add|remove|solve|create|build|new api|endpoint)", lower):
        caps.append(Capability.REPO_EDIT)
    if re.search(r"(branch|work on|start on|create branch|create|implement|fix|build|new api|endpoint)", lower):
        caps.append(Capability.REPO_BRANCH)
    if re.search(r"(test|check|lint|build|verify)", lower):
        caps.append(Capability.REPO_TEST)
    if re.search(r"(commit|save changes)", lower):
        caps.append(Capability.REPO_COMMIT)
    if re.search(r"(push|publish branch)", lower):
        caps.append(Capability.REPO_PUSH)
    if re.search(r"(pull request|\bpr\b|create a pr|create pr|open a pr|open pr|github pr)", lower):
        caps.append(Capability.GITHUB_PR)
    if re.search(r"(delete branch|reset|revert|hard reset|force push)", lower):
        caps.append(Capability.GIT_DESTRUCTIVE)

    return list(dict.fromkeys(caps))


def extract_repo_query(text: str, entries: list[RepoRegistryEntry]) -> str | None:
    lower = text.lower()
    for entry in entries:
        if entry.repo_id.lower() in lower or entry.display_name.lower() in lower:
            return entry.repo_id

    match = re.search(r"repo\s+([a-zA-Z0-9._/-]+)", text, re.IGNORECASE) or re.search(
        r"project\s+([a-zA-Z0-9._/-]+)", text, re.IGNORECASE
    )
    return match.group(1) if match else None


def classify_request(text: str, entries: list[RepoRegistryEntry]) -> ClassificationResult:
    capabilities = infer_capabilities(text)
    repo_query = extract_repo_query(text, entries)

    # Use LLM for classification
    kind, reasons = _llm_classify(text)

    # Override: if capabilities suggest code changes, it's a task (but not if it's a ticket-only request)
    if kind == WorkflowKind.QUERY and any(c != Capability.REPO_READ for c in capabilities):
        kind = WorkflowKind.TASK
        reasons.append("Capabilities suggest code changes.")

    if kind == WorkflowKind.TASK:
        for cap in (
            Capability.REPO_EDIT,
            Capability.REPO_BRANCH,
            Capability.REPO_TEST,
            Capability.REPO_COMMIT,
            Capability.REPO_PUSH,
            Capability.GITHUB_PR,
        ):
            if cap not in capabilities:
                capabilities.append(cap)
        reasons.append("Expanded to the default implementation workflow capabilities for repo tasks.")

    risk_level = RiskLevel.LOW
    lower = text.lower()
    if Capability.GITHUB_PR in capabilities or Capability.REPO_PUSH in capabilities:
        risk_level = RiskLevel.HIGH
        reasons.append("Includes push or PR capability.")
    elif re.search(r"(refactor|multiple files|whole repo|large task|migration)", lower):
        risk_level = RiskLevel.MEDIUM
        reasons.append("Contains broad-scope task language.")

    return ClassificationResult(
        kind=kind,
        repo_query=repo_query,
        capabilities=capabilities,
        risk_level=risk_level,
        reasons=reasons,
    )


def _llm_classify(text: str) -> tuple[WorkflowKind, list[str]]:
    """Use LLM to classify the message as query, task, or create_ticket."""
    client = OpenAI(api_key=config.openai_api_key) if config.openai_api_key else None
    if not client:
        return _fallback_classify(text)

    prompt = f"""Classify this Slack message as "query", "task", or "create_ticket".

- "query" = asking a question, greeting, checking status, casual chat, asking what someone is doing, any informational request
- "task" = requesting a code change, fix, deployment, PR creation, or any actionable coding work that needs implementation
- "create_ticket" = user wants to create a Linear/issue ticket WITHOUT solving it (e.g. "create a ticket for ...", "log a ticket", "file a bug for ...", "add this to Linear")

If the user says to both create a ticket AND solve/implement the task, classify as "task" (ticket creation happens automatically during task execution).

Message: "{text}"

Respond with ONLY valid JSON (no markdown): {{"kind": "query" or "task" or "create_ticket", "reason": "one sentence why"}}"""

    try:
        response = client.responses.create(
            model=config.vision_model,
            reasoning={"effort": "low"},
            input=[{"role": "user", "content": prompt}],
        )
        raw = (response.output_text or "").strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1] if "\n" in raw else raw[3:]
        if raw.endswith("```"):
            raw = raw[:-3].strip()
        if raw.startswith("json"):
            raw = raw[4:].strip()

        result = json.loads(raw)
        kind_str = result.get("kind", "query").lower()
        reason = result.get("reason", "LLM classification")

        if kind_str == "create_ticket":
            return WorkflowKind.CREATE_TICKET, [reason]
        if kind_str == "task":
            return WorkflowKind.TASK, [reason]
        return WorkflowKind.QUERY, [reason]

    except Exception as exc:
        log_error("classifier", "LLM classification failed, using fallback", exc)
        return _fallback_classify(text)


def _fallback_classify(text: str) -> tuple[WorkflowKind, list[str]]:
    """Keyword-based fallback if LLM is unavailable."""
    lower = text.lower()

    # Check for explicit ticket creation intent first
    ticket_hints = ["create a ticket", "create ticket", "log a ticket", "file a bug", "add to linear", "open a ticket"]
    if any(h in lower for h in ticket_hints):
        return WorkflowKind.CREATE_TICKET, ["Matched ticket creation keywords (fallback)."]

    task_hints = [
        "fix", "update", "change", "add", "remove", "solve",
        "refactor", "implement", "run", "test", "commit", "push",
        "pr", "pull request",
    ]
    query_hints = [
        "what", "why", "how", "which", "where", "status",
        "summary", "focus", "working on", "doing", "busy",
        "hey", "hi", "hello", "sup", "yo", "are you",
        "when", "who", "tell me", "can you",
    ]

    task_score = sum(1 for h in task_hints if h in lower)
    query_score = sum(1 for h in query_hints if h in lower)

    if task_score > query_score:
        return WorkflowKind.TASK, ["Matched task keywords (fallback)."]
    return WorkflowKind.QUERY, ["Matched query keywords or default (fallback)."]
