from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

from .utils import ensure_dir, resolve_from_cwd

load_dotenv()


def _get_env(name: str, fallback: str | None = None) -> str:
    value = os.environ.get(name, fallback)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def _get_optional_env(name: str, fallback: str | None = None) -> str | None:
    return os.environ.get(name, fallback)


class Config:
    owner_slack_user_id: str = _get_env("OWNER_SLACK_USER_ID", "U0000000000")
    slack_bot_token: str = _get_env("SLACK_BOT_TOKEN", "xoxb-placeholder")
    slack_user_token: str | None = _get_optional_env("SLACK_USER_TOKEN")
    slack_app_token: str = _get_env("SLACK_APP_TOKEN", "xapp-placeholder")
    slack_signing_secret: str = _get_env("SLACK_SIGNING_SECRET", "placeholder")
    workflow_port: int = int(_get_env("WORKFLOW_ORCHESTRATOR_PORT", "4010"))
    mcp_port: int = int(_get_env("CUSTOM_MCP_PORT", "4020"))
    db_path: str = resolve_from_cwd(_get_env("OPENCLAW_DB_PATH", "./data/workflow.sqlite"))
    observation_raw_dir: str = resolve_from_cwd(_get_env("OBSERVATION_RAW_DIR", "./data/observations/raw"))
    context_dir: str = resolve_from_cwd(_get_env("CONTEXT_DIR", "./data/context"))
    repo_registry_path: str = resolve_from_cwd(_get_env("REPO_REGISTRY_PATH", "./config/repos.json"))
    openclaw_workspace_root: str = resolve_from_cwd(
        _get_env("OPENCLAW_WORKSPACE_ROOT", "./data/runtime/openclaw-workspaces")
    )
    openclaw_command: str = _get_env("OPENCLAW_COMMAND", "openclaw")
    openclaw_agent_id: str = _get_env("OPENCLAW_AGENT_ID", "main")
    openclaw_timeout_seconds: int = int(_get_env("OPENCLAW_TIMEOUT_SECONDS", "900"))
    openai_api_key: str | None = _get_optional_env("OPENAI_API_KEY")
    vision_model: str = _get_env("VISION_MODEL", "gpt-5-mini")
    linear_api_key: str | None = _get_optional_env("LINEAR_API_KEY")
    linear_api_url: str = _get_env("LINEAR_API_URL", "https://api.linear.app/graphql")
    linear_team_id: str | None = _get_optional_env("LINEAR_TEAM_ID")
    linear_auto_create_ticket: bool = _get_env("LINEAR_AUTO_CREATE_TICKET", "false").lower() == "true"
    github_token: str | None = _get_optional_env("GITHUB_TOKEN")
    github_api_base_url: str = _get_env("GITHUB_API_BASE_URL", "https://api.github.com")
    app_base_url: str = _get_env("APP_BASE_URL", "http://127.0.0.1:4010")
    activitywatch_url: str | None = _get_optional_env("ACTIVITYWATCH_URL", "http://localhost:5600/api/0")
    activitywatch_poll_seconds: int = int(_get_env("ACTIVITYWATCH_POLL_SECONDS", "300"))
    screenshot_enabled: bool = _get_env("SCREENSHOT_ENABLED", "true").lower() == "true"
    screenshot_dir: str = resolve_from_cwd(_get_env("SCREENSHOT_DIR", "./data/observations/screenshots"))
    screenshot_exclude_apps: list[str] = [
        a.strip() for a in (_get_optional_env("SCREENSHOT_EXCLUDE_APPS") or "").split(",") if a.strip()
    ]
    screenshot_share: bool = _get_env("SCREENSHOT_SHARE", "false").lower() == "true"
    daily_report_enabled: bool = _get_env("DAILY_REPORT_ENABLED", "false").lower() == "true"
    daily_report_time: str = _get_env("DAILY_REPORT_TIME", "18:30")
    daily_report_email: str | None = _get_optional_env("DAILY_REPORT_EMAIL")


config = Config()


def ensure_runtime_dirs() -> None:
    ensure_dir(str(Path(config.db_path).parent))
    ensure_dir(config.observation_raw_dir)
    ensure_dir(config.context_dir)
    ensure_dir("data/runtime")
    ensure_dir(config.openclaw_workspace_root)
    if config.screenshot_enabled:
        ensure_dir(config.screenshot_dir)
