from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openclaw_setup.services.openclaw.invoker import (
    _prepare_repo_workspace,
    _ensure_repo_agent,
    _repo_agent_id,
    _run_with_openclaw_cli,
    RepoWorkspace,
)
from openclaw_setup.shared.types import RepoRegistryEntry


REPO = RepoRegistryEntry(
    repo_id="Platform Web",
    display_name="Platform Web",
    local_path="/tmp/platform-web",
    git_remote="origin",
    default_branch="main",
    staging_branch="staging",
    github_repo="scalecrx/platform-web",
    enabled=True,
    checks=[],
)


def test_repo_agent_id_sanitizes_repo_name():
    assert _repo_agent_id(REPO) == "repo-platform-web"


@pytest.mark.asyncio
async def test_ensure_repo_agent_reuses_existing_workspace_match():
    with tempfile.TemporaryDirectory() as repo_dir, tempfile.TemporaryDirectory() as workspace_root:
        repo = REPO.model_copy(update={"local_path": repo_dir})
        with patch("openclaw_setup.services.openclaw.invoker.config.openclaw_workspace_root", workspace_root):
            workspace = _prepare_repo_workspace(repo)
        with patch(
            "openclaw_setup.services.openclaw.invoker._list_openclaw_agents",
            AsyncMock(return_value=[{"id": "repo-platform-web", "workspace": workspace.workspace_dir}]),
        ):
            agent_id = await _ensure_repo_agent(workspace)

    assert agent_id == "repo-platform-web"


@pytest.mark.asyncio
async def test_ensure_repo_agent_creates_repo_scoped_agent_when_missing():
    with tempfile.TemporaryDirectory() as repo_dir, tempfile.TemporaryDirectory() as workspace_root:
        repo = REPO.model_copy(update={"local_path": repo_dir})
        with patch("openclaw_setup.services.openclaw.invoker.config.openclaw_workspace_root", workspace_root):
            workspace = _prepare_repo_workspace(repo)

        proc = MagicMock()
        proc.returncode = 0
        proc.communicate = AsyncMock(return_value=(b'{"agentId":"repo-platform-web"}', b""))

        with patch(
            "openclaw_setup.services.openclaw.invoker._list_openclaw_agents",
            AsyncMock(return_value=[{"id": "main", "workspace": "/Users/waleed/.openclaw/workspace"}]),
        ), patch(
            "openclaw_setup.services.openclaw.invoker.asyncio.create_subprocess_exec",
            AsyncMock(return_value=proc),
        ) as create_proc:
            agent_id = await _ensure_repo_agent(workspace)

    assert agent_id == "repo-platform-web"
    create_proc.assert_awaited_once()
    args = create_proc.await_args.args
    assert str(args[0]).endswith("openclaw")
    assert args[1:4] == ("agents", "add", "repo-platform-web")
    assert "--workspace" in args
    assert workspace.workspace_dir in args


def test_prepare_repo_workspace_creates_sidecar_symlink():
    with tempfile.TemporaryDirectory() as repo_dir, tempfile.TemporaryDirectory() as workspace_root:
        repo = REPO.model_copy(update={"local_path": repo_dir})
        with patch("openclaw_setup.services.openclaw.invoker.config.openclaw_workspace_root", workspace_root):
            workspace = _prepare_repo_workspace(repo)

        repo_link = Path(workspace.repo_path_in_workspace)
        assert repo_link.is_symlink()
        assert repo_link.resolve() == Path(repo_dir).resolve()
        assert Path(workspace.workspace_dir).parent == Path(workspace_root)


@pytest.mark.asyncio
async def test_run_with_openclaw_cli_uses_repo_agent_and_raw_prompt():
    workspace = RepoWorkspace(
        agent_id="repo-platform-web",
        workspace_dir="/tmp/openclaw-workspaces/platform-web",
        repo_path_in_workspace="/tmp/openclaw-workspaces/platform-web/repo",
    )
    proc = MagicMock()
    proc.returncode = 0
    proc.communicate = AsyncMock(return_value=(b'{"ok":true}', b""))

    with patch(
        "openclaw_setup.services.openclaw.invoker._prepare_repo_workspace",
        MagicMock(return_value=workspace),
    ), patch(
        "openclaw_setup.services.openclaw.invoker._ensure_repo_agent",
        AsyncMock(return_value="repo-platform-web"),
    ), patch(
        "openclaw_setup.services.openclaw.invoker.asyncio.create_subprocess_exec",
        AsyncMock(return_value=proc),
    ) as create_proc:
        result = await _run_with_openclaw_cli(REPO, "Improve the README formatting")

    assert result.parsed_output == {"ok": True}
    args = create_proc.await_args.args
    assert str(args[0]).endswith("openclaw")
    assert args[1:3] == ("agent", "--agent")
    assert "repo-platform-web" in args
    assert "--message" in args
    message = args[args.index("--message") + 1]
    assert "Improve the README formatting" in message
    assert workspace.repo_path_in_workspace in message
    assert create_proc.await_args.kwargs["cwd"] == workspace.workspace_dir


@pytest.mark.asyncio
async def test_run_with_openclaw_cli_rewrites_repo_path_into_sidecar_prompt():
    workspace = RepoWorkspace(
        agent_id="repo-platform-web",
        workspace_dir="/tmp/openclaw-workspaces/platform-web",
        repo_path_in_workspace="/tmp/openclaw-workspaces/platform-web/repo",
    )
    proc = MagicMock()
    proc.returncode = 0
    proc.communicate = AsyncMock(return_value=(b'{"ok":true}', b""))

    with patch(
        "openclaw_setup.services.openclaw.invoker._prepare_repo_workspace",
        MagicMock(return_value=workspace),
    ), patch(
        "openclaw_setup.services.openclaw.invoker._ensure_repo_agent",
        AsyncMock(return_value="repo-platform-web"),
    ), patch(
        "openclaw_setup.services.openclaw.invoker.asyncio.create_subprocess_exec",
        AsyncMock(return_value=proc),
    ) as create_proc:
        await _run_with_openclaw_cli(REPO, f"Work only in {REPO.local_path}")

    args = create_proc.await_args.args
    message = args[args.index("--message") + 1]
    assert REPO.local_path not in message
    assert workspace.repo_path_in_workspace in message
