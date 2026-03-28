from __future__ import annotations

import asyncio
import json
import re
from hashlib import sha1
from dataclasses import dataclass
from pathlib import Path

from openai import OpenAI

import os

from ...shared.config import config
from ...shared.logger import log, log_error
from ...shared.types import RepoRegistryEntry, TaskPlan
from ...shared.utils import redact_secrets


def _openclaw_env() -> dict[str, str]:
    """Build environment for OpenClaw subprocesses, ensuring node is on PATH."""
    env = os.environ.copy()
    # Ensure nvm node is on PATH even when running under launchd
    nvm_bin = Path.home() / ".nvm/versions/node"
    if nvm_bin.exists():
        node_versions = sorted(nvm_bin.iterdir(), reverse=True)
        if node_versions:
            node_bin = str(node_versions[0] / "bin")
            if node_bin not in env.get("PATH", ""):
                env["PATH"] = f"{node_bin}:{env.get('PATH', '')}"
    return env


@dataclass
class OpenClawInvocationResult:
    raw_output: str
    parsed_output: dict | None


@dataclass
class RepoWorkspace:
    agent_id: str
    workspace_dir: str
    repo_path_in_workspace: str


LINEAR_COMMIT_SKILL_PATH = Path(__file__).resolve().parents[3] / ".claude/skills/linear-commit/SKILL.md"


def _repo_agent_id(repo: RepoRegistryEntry) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", repo.repo_id.lower()).strip("-")
    return f"repo-{slug or 'workspace'}"


def _prepare_repo_workspace(repo: RepoRegistryEntry) -> RepoWorkspace:
    slug = re.sub(r"[^a-z0-9_-]+", "-", repo.repo_id.lower()).strip("-") or "workspace"
    workspace_dir = Path(config.openclaw_workspace_root) / slug
    repo_link = workspace_dir / "repo"

    workspace_dir.mkdir(parents=True, exist_ok=True)
    target = Path(repo.local_path).resolve()

    if repo_link.exists() or repo_link.is_symlink():
        current_target = repo_link.resolve() if repo_link.is_symlink() else repo_link
        if current_target != target:
            repo_link.unlink()

    if not repo_link.exists():
        repo_link.symlink_to(target, target_is_directory=True)

    return RepoWorkspace(
        agent_id=_repo_agent_id(repo),
        workspace_dir=str(workspace_dir),
        repo_path_in_workspace=str(repo_link),
    )


async def _list_openclaw_agents() -> list[dict]:
    proc = await asyncio.create_subprocess_exec(
        config.openclaw_command,
        "agents",
        "list",
        "--json",
        env=_openclaw_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_bytes, stderr_bytes = await proc.communicate()
    if proc.returncode != 0:
        err = stderr_bytes.decode().strip()
        raise RuntimeError(f"Failed to list OpenClaw agents: {err}")

    try:
        return json.loads(stdout_bytes.decode().strip() or "[]")
    except json.JSONDecodeError as exc:
        raise RuntimeError("OpenClaw agents list returned invalid JSON") from exc


async def _ensure_repo_agent(repo_workspace: RepoWorkspace) -> str:
    desired_workspace = repo_workspace.workspace_dir
    preferred_id = repo_workspace.agent_id
    agents = await _list_openclaw_agents()

    preferred = next((agent for agent in agents if agent.get("id") == preferred_id), None)
    if preferred and preferred.get("workspace") == desired_workspace:
        return preferred_id

    existing = next((agent for agent in agents if agent.get("workspace") == desired_workspace), None)
    if existing and existing.get("id"):
        return str(existing["id"])

    agent_id = preferred_id
    if preferred and preferred.get("workspace") != desired_workspace:
        # Replace stale agents that still point at an old repo-root workspace.
        delete_proc = await asyncio.create_subprocess_exec(
            config.openclaw_command,
            "agents",
            "delete",
            preferred_id,
            "--force",
            "--json",
            env=_openclaw_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, delete_stderr = await delete_proc.communicate()
        if delete_proc.returncode != 0:
            err = delete_stderr.decode().strip()
            suffix = sha1(desired_workspace.encode("utf-8")).hexdigest()[:8]
            agent_id = f"{preferred_id}-{suffix}"
            log("openclaw-invoker", f"Keeping stale agent `{preferred_id}` and using `{agent_id}` instead: {err}")

    proc = await asyncio.create_subprocess_exec(
        config.openclaw_command,
        "agents",
        "add",
        agent_id,
        "--workspace",
        desired_workspace,
        "--non-interactive",
        "--json",
        env=_openclaw_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_bytes, stderr_bytes = await proc.communicate()
    if proc.returncode != 0:
        err = stderr_bytes.decode().strip()
        raise RuntimeError(f"Failed to create OpenClaw agent for {preferred_id}: {err}")

    log("openclaw-invoker", f"Using OpenClaw agent `{agent_id}` for workspace {desired_workspace}")
    return agent_id


def build_task_prompt(
    *,
    repo: RepoRegistryEntry,
    task_plan: TaskPlan,
    base_branch: str,
    context_summary: str,
) -> str:
    caps = ", ".join(c.value for c in task_plan.allowed_capabilities)
    criteria = "\n".join(f"- {item}" for item in task_plan.done_criteria)
    skill_text = ""
    if LINEAR_COMMIT_SKILL_PATH.exists():
        skill_text = (
            "\n\nFollow this local workflow guidance when it applies:\n"
            f"{LINEAR_COMMIT_SKILL_PATH.read_text(encoding='utf-8')}"
        )
    return f"""\
You are working in the repository at: {repo.local_path}
You are on branch: {task_plan.target_branch} (based off {base_branch})

Goal:
{task_plan.goal}

Constraints:
- Work ONLY in {repo.local_path}
- Allowed capabilities: {caps}
- Do NOT push, merge, or create PRs — the orchestrator handles that
- Do NOT switch branches
- Do NOT leave backup, temp, scratch, or `.bak` files in the repo when you are done
- If you create temporary files while editing, delete them before finishing

Context:
{context_summary}

Done criteria:
{criteria}

Instructions:
1. Read the relevant files to understand what needs to change
2. Make the requested changes by writing/editing files
3. Verify your changes
4. Summarize what you changed{skill_text}"""


async def invoke_openclaw_task(
    *,
    repo: RepoRegistryEntry,
    task_plan: TaskPlan,
    current_branch: str,
    base_branch: str,
    context_summary: str,
) -> OpenClawInvocationResult:
    """Execute a coding task using OpenAI Codex/gpt-5-mini with shell access via subprocess."""

    prompt = build_task_prompt(
        repo=repo,
        task_plan=task_plan,
        base_branch=base_branch,
        context_summary=context_summary,
    )

    # Use a shell-based approach: create a script that gpt-5-mini can execute
    # by running claude code or a direct subprocess in the repo directory
    try:
        result = await _run_with_openclaw_cli(repo, prompt)
        return result
    except Exception as exc:
        log_error("openclaw-invoker", "OpenClaw CLI failed, trying direct approach", exc)
        return await _run_direct(repo, prompt)


async def _run_with_openclaw_cli(
    repo: RepoRegistryEntry, prompt: str
) -> OpenClawInvocationResult:
    """Run via OpenClaw CLI inside the repo-scoped workspace."""

    repo_workspace = _prepare_repo_workspace(repo)
    agent_id = await _ensure_repo_agent(repo_workspace)
    workspace_prompt = prompt.replace(repo.local_path, repo_workspace.repo_path_in_workspace)
    workspace_prompt = (
        f"The real project to work on is mounted at {repo_workspace.repo_path_in_workspace}.\n"
        f"Only read and edit files inside {repo_workspace.repo_path_in_workspace}.\n\n"
        f"{workspace_prompt}"
    )

    args = [
        config.openclaw_command,
        "agent",
        "--agent", agent_id,
        "--json",
        "--timeout", str(config.openclaw_timeout_seconds),
        "--message", workspace_prompt,
    ]

    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=repo_workspace.workspace_dir,
        env=_openclaw_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_bytes, stderr_bytes = await proc.communicate()
    raw = stdout_bytes.decode().strip()
    raw_output = redact_secrets(
        "\n".join(filter(None, [raw, stderr_bytes.decode().strip()]))
    )

    # Parse the JSON output to get the text
    parsed = None
    try:
        parsed = json.loads(raw)
    except Exception:
        pass

    return OpenClawInvocationResult(
        raw_output=raw_output,
        parsed_output=parsed,
    )


async def _run_direct(
    repo: RepoRegistryEntry, prompt: str
) -> OpenClawInvocationResult:
    """Fallback: use OpenAI API directly to generate a shell script, then execute it."""

    client = OpenAI(api_key=config.openai_api_key)
    if not client:
        return OpenClawInvocationResult(raw_output="No OpenAI API key configured", parsed_output=None)

    response = client.responses.create(
        model=config.vision_model,
        reasoning={"effort": "low"},
        input=[{
            "role": "user",
            "content": f"""You are a coding assistant. Generate a bash script that accomplishes this task.
The script will be executed in the directory: {repo.local_path}

IMPORTANT: Output ONLY the bash script, no explanations. Start with #!/bin/bash

{prompt}""",
        }],
    )

    script = (response.output_text or "").strip()
    if script.startswith("```"):
        script = script.split("\n", 1)[1] if "\n" in script else script[3:]
    if script.endswith("```"):
        script = script[:-3].strip()
    if script.startswith("bash"):
        script = script[4:].strip()

    log("openclaw-invoker", f"Executing generated script in {repo.local_path}")

    # Execute the script
    proc = await asyncio.create_subprocess_exec(
        "/bin/bash", "-c", script,
        cwd=repo.local_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_bytes, stderr_bytes = await proc.communicate()
    raw_output = redact_secrets(
        "\n".join(filter(None, [
            stdout_bytes.decode().strip(),
            stderr_bytes.decode().strip(),
        ]))
    )

    return OpenClawInvocationResult(
        raw_output=raw_output,
        parsed_output={"script": script, "output": raw_output, "returncode": proc.returncode},
    )
