from __future__ import annotations

import asyncio
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from ...shared.utils import format_iso_now, redact_secrets


@dataclass
class RepoState:
    branch: str
    is_clean: bool
    status_lines: list[str]
    diff_stat: str


@dataclass
class CommandResult:
    stdout: str
    stderr: str


def _candidate_node_bin_dirs() -> list[Path]:
    candidates: list[Path] = []
    env_path = os.environ.get("PATH", "")
    for segment in env_path.split(":"):
        if segment:
            candidates.append(Path(segment))

    nvm_root = Path.home() / ".nvm" / "versions" / "node"
    if nvm_root.exists():
        candidates.extend(sorted(nvm_root.glob("*/bin"), reverse=True))

    for path in (
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
    ):
        candidates.append(path)

    unique: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        key = str(path)
        if key not in seen and path.exists():
            unique.append(path)
            seen.add(key)
    return unique


def _resolve_node_tool(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for directory in _candidate_node_bin_dirs():
        candidate = directory / name
        if candidate.exists():
            return str(candidate)
    return None


def _build_shell_env() -> dict[str, str]:
    env = os.environ.copy()
    tool_dirs = []
    for tool_name in ("node", "npm", "npx"):
        tool_path = _resolve_node_tool(tool_name)
        if tool_path:
            tool_dirs.append(str(Path(tool_path).parent))

    current_path = env.get("PATH", "")
    path_parts = current_path.split(":") if current_path else []
    for directory in reversed(tool_dirs):
        if directory not in path_parts:
            path_parts.insert(0, directory)
    if path_parts:
        env["PATH"] = ":".join(path_parts)
    return env


def _normalize_shell_command(command: str) -> str:
    stripped = command.lstrip()
    for tool in ("npm", "npx", "node"):
        prefix = f"{tool} "
        if stripped.startswith(prefix):
            resolved = _resolve_node_tool(tool)
            if resolved:
                leading = command[: len(command) - len(stripped)]
                return f"{leading}{resolved}{stripped[len(tool):]}"
    return command


async def _run(command: str, args: list[str], cwd: str) -> CommandResult:
    proc = await asyncio.create_subprocess_exec(
        command,
        *args,
        cwd=cwd,
        env=_build_shell_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_bytes, stderr_bytes = await proc.communicate()
    if proc.returncode != 0:
        err = stderr_bytes.decode().strip()
        raise RuntimeError(f"{command} {' '.join(args)} failed (rc={proc.returncode}): {err}")
    return CommandResult(
        stdout=redact_secrets(stdout_bytes.decode().strip()),
        stderr=redact_secrets(stderr_bytes.decode().strip()),
    )


async def run_shell(command: str, cwd: str) -> CommandResult:
    # Avoid login-shell startup files such as ~/.zprofile, which can break
    # non-interactive repo checks and are not needed for local npm scripts.
    return await _run("/bin/zsh", ["-c", _normalize_shell_command(command)], cwd)


async def run_git(repo_path: str, *args: str) -> CommandResult:
    return await _run("git", list(args), repo_path)


async def inspect_repo(repo_path: str) -> RepoState:
    branch = (await run_git(repo_path, "rev-parse", "--abbrev-ref", "HEAD")).stdout
    status = (await run_git(repo_path, "status", "--porcelain")).stdout
    diff_stat = (await run_git(repo_path, "diff", "--stat")).stdout
    status_lines = [line for line in status.splitlines() if line]
    return RepoState(
        branch=branch,
        is_clean=len(status_lines) == 0,
        status_lines=status_lines,
        diff_stat=diff_stat,
    )


async def get_changed_files(repo_path: str) -> list[str]:
    status = await run_git(repo_path, "status", "--porcelain")
    changed: list[str] = []
    for line in status.stdout.splitlines():
        if not line:
            continue
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        changed.append(path)
    return changed


async def cleanup_transient_files(repo_path: str, changed_files: list[str]) -> list[str]:
    removed: list[str] = []
    for path in changed_files:
        if ".bak" not in path and "ai-assistant-openclaw/docs/screenshots/" not in path:
            continue
        target = Path(repo_path) / path
        if target.is_file() or target.is_symlink():
            target.unlink(missing_ok=True)
            removed.append(path)

    # Prune the stray nested screenshots directories if they became empty.
    for relative_dir in (
        "ai-assistant-openclaw/docs/screenshots",
        "ai-assistant-openclaw/docs",
        "ai-assistant-openclaw",
    ):
        target_dir = Path(repo_path) / relative_dir
        if target_dir.exists():
            try:
                target_dir.rmdir()
            except OSError:
                pass

    return removed


async def ensure_branch(repo_path: str, remote: str, base_branch: str, target_branch: str) -> None:
    try:
        await run_git(repo_path, "fetch", remote, base_branch)
    except RuntimeError:
        pass

    try:
        await run_git(repo_path, "checkout", base_branch)
    except RuntimeError:
        await run_git(repo_path, "checkout", "-B", base_branch, f"{remote}/{base_branch}")

    try:
        await run_git(repo_path, "pull", "--ff-only", remote, base_branch)
    except RuntimeError:
        pass

    await run_git(repo_path, "checkout", "-B", target_branch, base_branch)


async def commit_all(repo_path: str, message: str) -> str | None:
    state = await inspect_repo(repo_path)
    if state.is_clean:
        return None
    await run_git(repo_path, "add", "-A")
    await run_git(repo_path, "commit", "-m", message)
    return (await run_git(repo_path, "rev-parse", "HEAD")).stdout


async def push_branch(repo_path: str, remote: str, branch: str) -> None:
    await run_git(repo_path, "push", "-u", remote, branch)


async def run_repo_checks(
    repo_path: str, checks: list[str]
) -> list[dict[str, object]]:
    results: list[dict[str, object]] = []
    for command in checks:
        try:
            result = await run_shell(command, repo_path)
            results.append({
                "command": command,
                "ok": True,
                "output": "\n".join(filter(None, [result.stdout, result.stderr])),
            })
        except Exception as exc:
            results.append({"command": command, "ok": False, "output": str(exc)})
            break
    return results


def resolve_verification_commands(repo_path: str, configured_checks: list[str]) -> list[str]:
    return list(configured_checks)


async def get_latest_commit(repo_path: str) -> dict[str, str]:
    sha = (await run_git(repo_path, "rev-parse", "HEAD")).stdout
    subject = (await run_git(repo_path, "log", "-1", "--pretty=%s")).stdout
    return {"sha": sha, "subject": subject, "committed_at": format_iso_now()}


async def list_commits_by_author(repo_path: str, *, email: str, since: str) -> list[dict[str, str]]:
    result = await run_git(
        repo_path,
        "log",
        f"--since={since}",
        f"--author={email}",
        "--pretty=%H%x1f%s%x1f%aI",
    )
    commits: list[dict[str, str]] = []
    for line in result.stdout.splitlines():
        if not line:
            continue
        sha, subject, authored_at = (line.split("\x1f", 2) + ["", ""])[:3]
        commits.append({
            "sha": sha,
            "subject": subject,
            "authored_at": authored_at,
        })
    return commits
