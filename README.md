# OpenClaw Slack Workflow

AI-powered personal assistant that responds as you on Slack — answers questions about your activity, tracks time, creates Linear tickets, executes code tasks across repos, and creates PRs.

## Architecture

```
┌──────────────────────────────────────────────────────────────────┐
│                        SLACK (Socket Mode)                       │
│  Connects via WebSocket using App Token (xapp-)                  │
│  Listens for: @mentions and DMs                                  │
│  Replies as: you (using User Token xoxp-)                        │
│  Approval buttons: approve/reject interactive actions            │
└──────────────┬──────────────────────────────────┬────────────────┘
               │ HTTP POST                        │ approval actions
               ▼                                  ▼
┌──────────────────────────────────────────────────────────────────┐
│              WORKFLOW ORCHESTRATOR (FastAPI :4010)                │
│                                                                  │
│  1. Classifier (LLM) → decides: query, task, or create_ticket?   │
│                                                                  │
│  ┌─ CASUAL (fast path) ──┐                                      │
│  │ "ok","thanks","hey",  │  Skips context loading entirely.     │
│  │ "who are you?" etc    │  Quick 1-sentence LLM reply.         │
│  └────────────────────────┘                                      │
│  ┌─── QUERY PATH ──────────┐  ┌─── TASK PATH ─────────────────┐ │
│  │ Context Service          │  │ Linear: search → create ticket │ │
│  │  ├─ Loads ROLE/ACTIVITY  │  │ Policy Engine                  │ │
│  │  ├─ Time Service         │  │  ├─ Risk assessment (L/M/H)   │ │
│  │  ├─ LLM generates reply  │  │  ├─ Approval gate (Slack)     │ │
│  │  └─ Screenshot (if LLM   │  │  └─ Task plan generation      │ │
│  │     says [SHOW_SS])      │  │                               │ │
│  └──────────────────────────┘  │ OpenClaw CLI Invoker           │ │
│                                │  ├─ Runs `openclaw agent`     │ │
│  ┌─ CREATE_TICKET PATH ────┐  │  │    with cwd=repo path       │ │
│  │ Search Linear first     │  │  ├─ Uses linear-commit skill   │ │
│  │  ├─ Found → show it     │  │  └─ Timeout: 900s              │ │
│  │  └─ Not found → create  │  │                               │ │
│  │    via GraphQL API      │  │ Git Operations                 │ │
│  └──────────────────────────┘  │  ├─ ensure branch              │ │
│                                │  ├─ commit + push              │ │
│                                │  └─ run checks (lint/build)    │ │
│                                │                               │ │
│                                │ GitHub Client                  │ │
│                                │  └─ Create PR via API          │ │
│                                │                               │ │
│                                │ Post-PR: comment on Linear     │ │
│                                │  ticket with branch/PR/files   │ │
│                                └───────────────────────────────┘ │
│                                                                  │
│  SQLite DB: slack_events, workflow_requests, task_runs,          │
│             approvals, pr_records                                │
└──────────────────────────────────────────────────────────────────┘
               │ in-process tool calls
               ▼
┌──────────────────────────────────────────────────────────────────┐
│                  MCP SERVER (FastMCP :4020)                       │
│                                                                  │
│  Provides typed tools for both in-process orchestrator           │
│  and external agents (OpenClaw) over HTTP:                       │
│                                                                  │
│  context_get_activity_log()    repo_resolve(query)               │
│  context_get_role()            repo_list_allowed()               │
│  context_get_responsibilities() approval_create/resolve()        │
│  context_get_time_breakdown()  slack_post_thread_update()        │
│  github_create_pr_record()     run_record_progress()             │
└──────────────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────┐
│              ACTIVITY TRACKING (background services)             │
│                                                                  │
│  ActivityWatch App (localhost:5600)                               │
│    ├─ aw-watcher-window → window focus events                    │
│    └─ aw-watcher-afk → idle detection                            │
│            │                                                     │
│            ▼                                                     │
│  AW Poller (polls every 180s)                                    │
│    ├─ Fetches events from AW REST API                            │
│    ├─ Captures macOS screenshot (screencapture)                  │
│    └─ Writes → data/observations/raw/activitywatch.jsonl         │
│                                                                  │
│  Observation Indexer (watches raw/ dir)                           │
│    ├─ Reads JSONL + screenshots                                  │
│    ├─ Vision API (gpt-5-mini) → screenshot descriptions          │
│    ├─ LLM batch summary → day overview, projects, role           │
│    └─ Writes → data/context/                                     │
│         ├── ACTIVITY_LOG.md  (timeline + screenshots)            │
│         ├── ROLE.md          (who you are)                       │
│         ├── RESPONSIBILITIES.md (current focus)                  │
│         └── SKILL.md         (expertise areas)                   │
└──────────────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────┐
│                    REPO REGISTRY (repos.json)                    │
│                                                                  │
│  9 local repos in /authornate-company/scale-crx/                 │
│  Each defines: local_path, github_repo, branch, checks           │
│  OpenClaw runs with cwd set to the target repo directory         │
└──────────────────────────────────────────────────────────────────┘
```

## How Slack is Connected

1. **App Token** (`xapp-`) — enables Socket Mode (WebSocket, no public URL needed)
2. **User Token** (`xoxp-`) — sends messages and uploads files **as you** (not as a bot)
3. **Slack Bolt** (`AsyncApp`) listens for `message` events and `approval_*` button actions
4. Messages are forwarded via HTTP to the orchestrator at `:4010`
5. Replies go back through `chat_postMessage` + `files_upload_v2` (for screenshots)

## How Tasks Are Executed

1. **Linear ticket** — Searches for an existing ticket matching the task. If none found, creates one automatically via GraphQL API
2. **Branch** — Creates a feature branch named `feature/<ticket-id>-<slug>` (or `codex/slack-<slug>` without a ticket)
3. **OpenClaw** — Builds a task prompt (goal, constraints, context, linear-commit skill) and runs `openclaw agent --message "..." --timeout 900` in the repo
4. **Verification** — Runs configured repo checks (lint, build, tests)
5. **Commit & PR** — Commits with `<TICKET-ID>: <summary>` prefix, pushes, creates PR via GitHub API
6. **Linear comment** — Posts a structured comment on the ticket with branch, commit, PR link, changed files, and check results

## Services

| Service | Command | Port |
|---------|---------|------|
| All core (MCP + orchestrator + Slack) | `uv run dev-all` | 4010, 4020 |
| ActivityWatch poller | `uv run dev-activitywatch` | — |
| Observation indexer | `uv run dev-observations` | — |

## Setup

1. Copy `.env.example` → `.env` and fill in tokens
2. Configure repos in `config/repos.json`
3. `uv sync --group dev`
4. Start services (see [RUNNING.md](RUNNING.md))

## Linear Integration

| Slack message | What happens |
|---|---|
| "create a ticket for fixing the login page" | Searches Linear for duplicates → creates ticket if new → replies with ticket link |
| "solve the auth redirect bug in scale-crx" | Searches Linear → creates ticket → executes task → commits → PR → comments on ticket |
| "fix ENG-123" | Fetches ENG-123 → uses it for branch naming → executes → PR → comments on ticket |
| "what are my assigned tickets?" | Lists open Linear tickets assigned to you |

Requires `LINEAR_API_KEY` and `LINEAR_TEAM_ID` in `.env`.

## Smart Reply Handling

Casual messages skip the heavy context pipeline (no MCP calls, no activity log, no time tracking):

| Message type | Examples | Response |
|---|---|---|
| Acknowledgments | "ok", "thanks", "sounds good", "cool" | Quick 1-liner, no context loaded |
| Deferred | "I'll let you know", "brb", "let me check" | Quick 1-liner |
| Greetings | "hey", "good morning", "salam" | Natural short greeting |
| About-me | "who are you?", "what can you do?" | Describes capabilities |
| Activity/work questions | "what are you working on?", "time spent on X?" | Full pipeline (context + time + screenshots) |

## Key Env Variables

| Variable | Purpose |
|----------|---------|
| `SLACK_USER_TOKEN` | Send messages/files as you (needs `chat:write`, `files:write`) |
| `SLACK_APP_TOKEN` | Socket Mode WebSocket connection |
| `SCREENSHOT_SHARE` | Attach screenshots in Slack replies (`true`/`false`) |
| `OPENCLAW_COMMAND` | CLI binary name (default: `openclaw`) |
| `VISION_MODEL` | LLM for context generation (default: `gpt-5-mini`) |
| `LINEAR_API_KEY` | Linear API key for ticket operations |
| `LINEAR_TEAM_ID` | Default Linear team for new tickets |
| `GITHUB_TOKEN` | GitHub PAT for PR creation |

## Custom MCP Server

Built with FastMCP, served on `:4020`. Provides a single tool layer used by both the orchestrator (in-process) and external agents like OpenClaw (over HTTP).

**Tools:**

| Tool | What it does |
|------|-------------|
| `context_get_activity_log()` | What you've been doing — timeline with app switches, screenshots |
| `context_get_role()` | Who you are — role, expertise, app usage profile |
| `context_get_responsibilities()` | Current focus — active projects, recent tasks |
| `context_get_time_breakdown(query, period)` | Time spent per app/project — "how long on Code today?" |
| `repo_resolve(query)` | Find a repo by name/alias from the registry |
| `repo_list_allowed()` | List all registered repos |
| `approval_create(...)` | Create an approval ticket for risky tasks |
| `approval_resolve(id, decision)` | Approve or reject a pending task |
| `slack_post_thread_update(...)` | Post a message into a Slack thread |
| `github_create_pr_record(...)` | Create a GitHub PR and record it in the DB |
| `run_record_progress(...)` | Update task run state in the audit store |

**Two access modes:**
- **In-process** — Orchestrator calls tools directly via `MCPClient` (no network, just function calls)
- **HTTP** — External agents call the same tools over `http://127.0.0.1:4020` via streamable-http transport

**Why MCP?** One tool layer for everything. Internal code and external agents use the same functions. Adding a new MCP client (Claude Desktop, another agent) requires zero changes.
