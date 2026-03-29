# Observability SDK — TypeScript Port Plan

Standalone TypeScript package: real-time activity tracking + screenshot capture + time analytics + LLM-powered context + Slack bot that answers questions about what the user is doing. Plug-and-play for any developer.

## What Gets Ported

| Python source | TS module | What it does |
|---|---|---|
| **Collectors** | | |
| `observation/activitywatch.py` | `src/collectors/activitywatch.ts` | Polls AW REST API, transforms events, writes JSONL |
| `observation/activitywatch.py` `_capture_screenshot()` | `src/collectors/screenshot.ts` | Platform-specific screenshot capture (macOS/Linux/Windows) |
| **Indexer + Vision** | | |
| `observation/indexer.py` | `src/indexer/indexer.ts` | Reads raw JSONL, calls vision LLM, generates context files |
| `observation/vision.py` | `src/indexer/vision.ts` | Screenshot description + batch activity summary via OpenAI |
| **Analytics** | | |
| `workflow/time_service.py` | `src/analytics/time-service.ts` | Computes durations from consecutive events, filters, aggregates |
| **Slack Bot** | | |
| `slack/ingest.py` | `src/slack/ingest.ts` | Socket Mode listener — DMs and @mentions, dedup, forward to handler |
| `slack/client.py` | `src/slack/client.ts` | Send replies as user (user token), upload screenshots, approval buttons |
| **Context + Query** | | |
| `workflow/context_service.py` | `src/query/context-service.ts` | Load context, classify casual vs full, LLM reply, screenshot attach |
| `workflow/context_service.py` lightweight | `src/query/lightweight.ts` | Fast path for "ok", "hey", "who are you?" — skip context pipeline |
| **Shared** | | |
| `shared/types.py` | `src/types.ts` | Core schemas: ObservationRecord, SlackEnvelope, TimeEntry, etc. |
| `shared/db.py` | `src/db/database.ts` | SQLite for slack_events, thread context, dedup |
| `shared/utils.py` | `src/utils/redact.ts` | Strip tokens/keys from text |

**NOT ported** (out of scope — these are specific to the orchestrator project):
- Workflow orchestrator, classifier, policy engine
- OpenClaw invoker, repo registry, git operations
- GitHub/Linear clients, MCP server

---

## Target Package Structure

```
observability-sdk/
├── package.json
├── tsconfig.json
├── .env.example
├── src/
│   ├── index.ts                       # Public API exports
│   ├── types.ts                       # All schemas (Zod + TS types)
│   ├── config.ts                      # SDK config (constructor + env + defaults)
│   │
│   ├── collectors/
│   │   ├── activitywatch.ts           # AW poller: poll loop, bucket resolution, event transform
│   │   └── screenshot.ts             # Cross-platform screenshot capture + cleanup
│   │
│   ├── indexer/
│   │   ├── indexer.ts                 # Raw JSONL → vision → context markdown files
│   │   ├── vision.ts                  # OpenAI vision: describe_screenshot + summarize_activity
│   │   └── renderer.ts               # Renders ACTIVITY_LOG.md, ROLE.md, RESPONSIBILITIES.md
│   │
│   ├── analytics/
│   │   ├── time-service.ts            # Duration computation, filtering, aggregation
│   │   └── project-inference.ts       # Infer project from app + window title
│   │
│   ├── slack/
│   │   ├── ingest.ts                  # Socket Mode listener (Bolt), event dedup, route to handler
│   │   ├── client.ts                  # SlackNotifier: post replies, upload screenshots, approvals
│   │   └── handler.ts                 # Routes Slack messages → context service → reply
│   │
│   ├── query/
│   │   ├── context-service.ts         # Load context snapshot, call LLM, attach screenshots
│   │   └── lightweight.ts             # Casual message classifier + fast-path responses
│   │
│   ├── db/
│   │   └── database.ts               # SQLite: slack_events, thread context, event dedup
│   │
│   └── utils/
│       ├── redact.ts                  # Secret redaction (tokens, API keys)
│       ├── logger.ts                  # Simple structured logger
│       └── fs.ts                      # File read/write helpers
│
├── tests/
│   ├── activitywatch.test.ts
│   ├── screenshot.test.ts
│   ├── indexer.test.ts
│   ├── vision.test.ts
│   ├── time-service.test.ts
│   ├── project-inference.test.ts
│   ├── slack-handler.test.ts
│   ├── lightweight.test.ts
│   ├── context-service.test.ts
│   └── redact.test.ts
│
└── examples/
    ├── basic-poller.ts                # Minimal: start polling, print events
    ├── time-query.ts                  # Query time spent today
    ├── slack-bot.ts                   # Full Slack bot: tracking + answers questions
    └── full-stack.ts                  # Everything: poller + indexer + Slack + time
```

---

## Public API Design

```typescript
// === Configuration ===
interface ObservabilityConfig {
  // ActivityWatch
  activitywatchUrl?: string;           // default: "http://localhost:5600/api/0"
  pollIntervalSeconds?: number;        // default: 300
  initialLookbackMinutes?: number;     // default: 120

  // Screenshots
  screenshotEnabled?: boolean;         // default: true
  screenshotDir?: string;              // default: "./data/screenshots"
  screenshotMaxAgeHours?: number;      // default: 24
  screenshotExcludeApps?: string[];    // default: []
  screenshotShare?: boolean;           // default: false — attach in Slack replies

  // Data directories
  rawDir?: string;                     // default: "./data/observations/raw"
  contextDir?: string;                 // default: "./data/context"

  // OpenAI (for vision + context replies)
  openaiApiKey?: string;
  visionModel?: string;                // default: "gpt-5-mini"

  // Slack
  slackBotToken?: string;             // xoxb- token
  slackUserToken?: string;            // xoxp- token (replies appear as the user)
  slackAppToken?: string;             // xapp- token (Socket Mode)
  slackSigningSecret?: string;

  // User profile (replaces all hardcoded references)
  timezone?: string;                   // default: "UTC", e.g. "Asia/Karachi"
  userName?: string;                   // e.g. "John" — used in LLM prompts
  userSlackHandle?: string;            // e.g. "john.doe" — used in LLM persona
  userRole?: string;                   // e.g. "Frontend engineer at Acme"

  // Noise filtering
  noiseApps?: string[];                // default: ["system", "loginwindow", ...]
  maxGapSeconds?: number;              // default: 300 (idle threshold)

  // Database
  dbPath?: string;                     // default: "./data/observability.sqlite"
}

// === Core Classes ===

// 1. Collector — polls AW + captures screenshots
class ActivityCollector {
  constructor(config?: Partial<ObservabilityConfig>);
  start(): Promise<void>;              // starts poll loop
  stop(): void;                        // stops polling
  pollOnce(): Promise<ObservationRecord[]>;
  onEvent(cb: (records: ObservationRecord[]) => void): void;
}

// 2. Indexer — raw JSONL → context markdown
class ActivityIndexer {
  constructor(config?: Partial<ObservabilityConfig>);
  runOnce(): Promise<void>;
  watch(): Promise<void>;              // watch raw dir for changes
  getActivityLog(): string;
  getRole(): string;
  getResponsibilities(): string;
}

// 3. Time Analytics — query time spent
class TimeService {
  constructor(config?: Partial<ObservabilityConfig>);
  query(options?: { filter?: string; period?: string }): TimeBreakdown;
  getDailySummary(period?: string): TimeBreakdown;
  findNearestScreenshot(options?: {
    filter?: string; period?: string; targetTime?: string;
  }): string | null;
}

// 4. Slack Bot — listens and replies
class SlackBot {
  constructor(config?: Partial<ObservabilityConfig>);
  start(): Promise<void>;              // starts Socket Mode listener
  stop(): Promise<void>;
}

// 5. All-in-one
class Observability {
  collector: ActivityCollector;
  indexer: ActivityIndexer;
  time: TimeService;
  slack: SlackBot;
  constructor(config?: Partial<ObservabilityConfig>);
  start(): Promise<void>;              // starts everything
  stop(): Promise<void>;
}
```

---

## How the Slack Flow Works (ported from Python)

```
User sends DM or @mention on Slack
        │
        ▼
┌─ SlackBot (ingest.ts) ──────────────────────────────┐
│  Socket Mode via @slack/bolt                         │
│  1. Filter: skip own messages, bot messages, edits   │
│  2. Detect: DMs or @mentions only                    │
│  3. Dedup: check sqlite for event_id                 │
│  4. Store: save to slack_events table                │
│  5. Route → handler.ts                               │
└──────────────────────────────────────────────────────┘
        │
        ▼
┌─ Handler (handler.ts) ───────────────────────────────┐
│  1. Load thread context from DB (last 12 messages)   │
│  2. Build query with thread context prefix           │
│  3. Call contextService.answerQuery(text)             │
│  4. Post reply via SlackNotifier                     │
│  5. Upload screenshot if [SHOW_SCREENSHOT]           │
│  6. Store assistant reply in DB for thread memory    │
└──────────────────────────────────────────────────────┘
        │
        ▼
┌─ ContextService (context-service.ts) ────────────────┐
│  Fast path (lightweight.ts):                         │
│    "ok","thanks","hey" → skip context, quick reply   │
│    "who are you?" → describe capabilities            │
│                                                      │
│  Full path:                                          │
│    1. Load ACTIVITY_LOG, ROLE, RESPONSIBILITIES      │
│    2. Get time breakdown for today                   │
│    3. Build LLM prompt with context + user profile   │
│    4. LLM generates reply (as the user's persona)    │
│    5. If [SHOW_SCREENSHOT] → find nearest screenshot │
└──────────────────────────────────────────────────────┘
```

---

## Implementation Plan — Step by Step

### Phase 1: Scaffold + Types + Config

1. `npm init`, `tsconfig.json`, install deps: `tsx`, `vitest`, `zod`, `dotenv`, `better-sqlite3`
2. **`src/types.ts`** — Port all schemas as Zod + TS types:
   - `ObservationRecord`, `TimeEntry`, `TimeBreakdown`
   - `SlackEventEnvelope`, `SlackAttachment`
3. **`src/config.ts`** — Zod-validated config from constructor args + env vars + defaults
   - All user-specific values configurable: `userName`, `userRole`, `timezone`, `userSlackHandle`
4. **`src/utils/`** — `logger.ts`, `redact.ts`, `fs.ts`
5. **`src/db/database.ts`** — SQLite via `better-sqlite3`:
   - `slack_events` table (event_id, user_id, channel_id, thread_ts, message_ts, text)
   - `hasEvent(id)`, `insertEvent(envelope)`, `getThreadMessages(channel, thread_ts, limit)`
6. **Tests**: config validation, redaction, DB round-trip

### Phase 2: ActivityWatch Collector

1. **`src/collectors/activitywatch.ts`** — Port full poll loop:
   - `resolveBuckets()` — find window + AFK bucket IDs via `fetch()`
   - `fetchEventsSince()` — get events after cutoff, filter client-side
   - `eventToRecord()` — transform AW event → `ObservationRecord`
   - `pollOnce()` — single cycle: fetch → transform → attach screenshot → write JSONL
   - `start()` — `setInterval` poll loop
   - `onEvent(cb)` — hook for consumers to react to new events
2. **`src/collectors/screenshot.ts`** — Cross-platform capture:
   - macOS: `screencapture -x -C <path>`
   - Linux: `gnome-screenshot -f <path>` or `scrot <path>`
   - Windows: PowerShell screenshot
   - `cleanup()` — delete old screenshots
   - Privacy: skip excluded apps, delete screenshot if foreground app is excluded
3. **Tests**: mock AW API, verify event transform, screenshot cleanup

### Phase 3: Vision + Indexer

1. **`src/indexer/vision.ts`** — Port `VisionFallback`:
   - `describeScreenshot(path)` — base64 + OpenAI vision
   - `summarizeActivity(events)` — batch summary → structured JSON
2. **`src/indexer/renderer.ts`** — Markdown renderers:
   - `renderActivityLog()`, `renderRole()`, `renderResponsibilities()`
   - Use `config.userName` instead of hardcoded name
3. **`src/indexer/indexer.ts`** — Port `ObservationIndexer`:
   - `runOnce()` — load → vision → render context files
   - `watch()` — `chokidar` for file changes
   - Cache (JSON, capped 500 entries)
4. **Tests**: mock OpenAI, verify rendering, cache behavior

### Phase 4: Time Service

1. **`src/analytics/project-inference.ts`** — Port `_infer_project()`:
   - Editor detection, terminal paths, browser heuristics
2. **`src/analytics/time-service.ts`** — Port `TimeService`:
   - `resolvePeriod()` using `config.timezone` (not hardcoded PKT)
   - Duration from consecutive event gaps, capped at `maxGapSeconds`
   - Filter by project/app/title substring
   - Aggregate totals, format human-readable
   - `findNearestScreenshot()` — proximity sort
3. **Tests**: duration math, period resolution, filtering

### Phase 5: Slack Bot + Context Service

1. **`src/slack/ingest.ts`** — Port `start_slack_ingest()`:
   - `@slack/bolt` `App` with Socket Mode
   - Auth test to get own user ID → skip own messages
   - Listen for `message` events: DMs + @mentions
   - Dedup via `db.hasEvent(eventId)`
   - Store in `db.insertEvent(envelope)`
   - Route to handler
2. **`src/slack/client.ts`** — Port `SlackNotifier`:
   - `postThreadUpdate()` — `chat.postMessage` in thread
   - `postThreadWithScreenshot()` — text reply + `files.uploadV2`
   - Uses user token (`xoxp-`) so replies appear as the user
3. **`src/slack/handler.ts`** — Message routing (simplified orchestrator):
   - Load thread context from DB
   - Build query with thread prefix
   - Call `contextService.answerQuery()`
   - Post reply, upload screenshot if needed
   - Store assistant reply in DB for thread memory
4. **`src/query/context-service.ts`** — Port `ContextService`:
   - `answerQuery(text)` — main entry point
   - Fast path: `classifyLightweight()` → `generateLightweight()`
   - Full path: load context files + time data → LLM prompt → reply
   - LLM prompt uses `config.userName`, `config.userRole`, `config.timezone`
   - `[SHOW_SCREENSHOT]` tag → find nearest screenshot
5. **`src/query/lightweight.ts`** — Port casual message classifier:
   - Ack phrases, deferred phrases, greetings, about-me detection
   - Activity-word exclusion so "what are you working on?" goes to full path
6. **Tests**: mock Slack events, handler routing, lightweight classification, context service

### Phase 6: All-in-One + Examples

1. **`src/index.ts`** — Export everything: `Observability`, `ActivityCollector`, `ActivityIndexer`, `TimeService`, `SlackBot`, types
2. **`examples/slack-bot.ts`** — Full working example:
   ```typescript
   import { Observability } from '@authornate/observability-sdk';

   const obs = new Observability({
     // Slack
     slackUserToken: process.env.SLACK_USER_TOKEN,
     slackAppToken: process.env.SLACK_APP_TOKEN,
     slackSigningSecret: process.env.SLACK_SIGNING_SECRET,

     // OpenAI (for context answers + vision)
     openaiApiKey: process.env.OPENAI_API_KEY,

     // User profile
     userName: 'John',
     userSlackHandle: 'john.doe',
     userRole: 'Frontend engineer at Acme',
     timezone: 'America/New_York',

     // Optional
     screenshotShare: true,
   });

   await obs.start();
   // Now: AW polling + screenshot capture + indexer + Slack bot all running
   // User DMs or @mentions → bot answers about their activity, time, screenshots
   ```
3. **`examples/basic-poller.ts`** — Just tracking, no Slack
4. **`examples/time-query.ts`** — Just time analytics
5. Build with `tsup` (ESM + CJS), README, `.env.example`

---

## Key Differences from Python Version

| Aspect | Python (current) | TypeScript (SDK) |
|---|---|---|
| Hardcoded user | "Waleed", PKT timezone, washraf@ | All from `config.*` |
| Slack library | `slack_bolt` (Python) | `@slack/bolt` (Node) |
| Slack connection | Separate ingest → HTTP → orchestrator | Direct: ingest → handler → context (in-process) |
| Screenshot capture | macOS only (`screencapture`) | Cross-platform (macOS/Linux/Windows) |
| File watching | `watchdog` | `chokidar` |
| HTTP client | `httpx` | Native `fetch` |
| Database | raw SQLite via `sqlite3` | `better-sqlite3` (synchronous, faster) |
| OpenAI client | `openai` Python SDK | `openai` npm package |
| Data validation | Pydantic | Zod |
| Testing | pytest + unittest.mock | vitest |
| Config | `.env` + class attributes | Constructor args + `.env` fallback (Zod) |
| Architecture | 5 separate processes | Single process, all-in-one |

---

## Dependencies

```json
{
  "dependencies": {
    "@slack/bolt": "^4.x",
    "@slack/web-api": "^7.x",
    "openai": "^5.x",
    "better-sqlite3": "^11.x",
    "zod": "^3.x",
    "chokidar": "^4.x",
    "dotenv": "^16.x"
  },
  "devDependencies": {
    "typescript": "^5.x",
    "vitest": "^3.x",
    "tsup": "^8.x",
    "tsx": "^4.x",
    "@types/better-sqlite3": "^7.x",
    "@types/node": "^22.x"
  }
}
```

---

## What a Consumer Gets

After `npm install @authornate/observability-sdk` and adding their tokens to `.env`:

1. **Activity tracking** — AW poller + screenshots running in background
2. **Context generation** — LLM-powered ACTIVITY_LOG.md, ROLE.md, RESPONSIBILITIES.md updated automatically
3. **Slack bot** — DM or @mention and ask:
   - "what am I working on?" → answers from activity context
   - "how much time did I spend on project X?" → time analytics
   - "what was I doing at 3pm?" → finds nearest screenshot
   - "hey" / "thanks" / "ok" → quick casual reply, no heavy processing
   - "who are you?" → describes capabilities
4. **Thread memory** — bot remembers conversation context within Slack threads
5. **Screenshot sharing** — optionally attaches screenshots in Slack replies

All of this with zero hardcoded user info — just pass `userName`, `timezone`, `userRole` in config.

---

## Estimated Effort

| Phase | Scope | Estimate |
|---|---|---|
| 1. Scaffold + Types + DB | Config, types, utils, sqlite | ~3 hours |
| 2. AW Collector | Poller + screenshot | ~3 hours |
| 3. Vision + Indexer | LLM integration + markdown | ~4 hours |
| 4. Time Service | Duration math + analytics | ~2 hours |
| 5. Slack + Context Service | Bot, handler, query, lightweight | ~5 hours |
| 6. All-in-one + Examples | Integration, examples, build | ~2 hours |
| **Total** | | **~19 hours** |
