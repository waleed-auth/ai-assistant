# Running the Services

## Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) package manager
- `.env` file configured (copy from `.env.example`)
- [ActivityWatch](https://activitywatch.net/) running locally (optional, for activity tracking)

## Services Overview

| Service | Command | Port | Description |
|---------|---------|------|-------------|
| **Core (all-in-one)** | `uv run dev-all` | 4010, 4020 | MCP server + Workflow orchestrator + Slack ingest |
| **ActivityWatch poller** | `uv run dev-activitywatch` | — | Polls AW API, captures screenshots, writes JSONL |
| **Observation indexer** | `uv run dev-observations` | — | Watches raw data, generates context files via LLM |

Individual core services (if you prefer running them separately):

| Service | Command | Port |
|---------|---------|------|
| Workflow orchestrator | `uv run dev-workflow` | 4010 |
| MCP server | `uv run dev-mcp` | 4020 |
| Slack ingest | `uv run dev-slack` | — |

---

## Start All Services

### Option 1: Using launchd (auto-restart, runs in background)

```bash
# Start core services (MCP + orchestrator + Slack)
launchctl load ~/Library/LaunchAgents/com.authornate.openclaw-services.plist

# Start ActivityWatch poller + observation indexer
nohup uv run dev-activitywatch > /tmp/aw-poller.log 2>&1 &
nohup uv run dev-observations > /tmp/obs-indexer.log 2>&1 &
```

### Option 2: Manual (foreground, good for debugging)

Run each in a separate terminal:

```bash
# Terminal 1 — core services
uv run dev-all

# Terminal 2 — ActivityWatch poller
uv run dev-activitywatch

# Terminal 3 — observation indexer
uv run dev-observations
```

---

## Stop All Services

```bash
# Stop launchd-managed core services
launchctl unload ~/Library/LaunchAgents/com.authornate.openclaw-services.plist

# Stop background poller + indexer
pkill -f "dev-activitywatch"
pkill -f "dev-observations"
pkill -f "openclaw_setup"
```

If ports are still occupied:

```bash
lsof -ti :4010,:4020 | xargs kill -9
```

---

## Verify Services Are Running

```bash
# Health check (orchestrator)
curl http://127.0.0.1:4010/health
# Expected: {"ok":true}

# Check ports
lsof -i :4010
lsof -i :4020

# Check launchd status
launchctl list | grep openclaw-services

# Check poller/indexer
ps aux | grep -E "dev-activitywatch|dev-observations" | grep -v grep
```

---

## Logs

```bash
# Core services (launchd)
tail -f ~/.openclaw/logs/openclaw-services.log
tail -f ~/.openclaw/logs/openclaw-services.err.log

# ActivityWatch poller (if started with nohup)
tail -f /tmp/aw-poller.log

# Observation indexer (if started with nohup)
tail -f /tmp/obs-indexer.log
```

---

## Clear Old Data

```bash
# Clear ActivityWatch event history
> data/observations/raw/activitywatch.jsonl

# Clear generated activity log
> data/context/ACTIVITY_LOG.md

# Clear screenshots
rm -f data/observations/screenshots/screenshot_*.png
```

---

## Environment Variables

Key variables in `.env`:

| Variable | Description | Default |
|----------|-------------|---------|
| `SCREENSHOT_ENABLED` | Capture screenshots during AW polling | `true` |
| `SCREENSHOT_SHARE` | Attach screenshots to Slack replies | `false` |
| `ACTIVITYWATCH_POLL_SECONDS` | How often to poll AW (seconds) | `300` |
| `OPENCLAW_TIMEOUT_SECONDS` | Max time for task execution | `900` |
| `LINEAR_API_KEY` | Linear API key for ticket operations | — |
| `LINEAR_TEAM_ID` | Default Linear team for new tickets | — |
| `GITHUB_TOKEN` | GitHub PAT for PR creation | — |

After changing `.env`, restart the services for changes to take effect.
