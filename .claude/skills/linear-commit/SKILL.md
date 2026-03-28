---
name: linear-commit
description: Lint, fix, create a Linear ticket (if needed), commit with ticket ID prefix, push, and comment on the Linear ticket with full change details.
---

# Linear Commit Workflow

Run the full pre-commit quality pipeline, tie the commit to a Linear ticket, push the branch, and leave a detailed comment on the ticket.

## Inputs

The user may optionally provide a Linear ticket ID (e.g. `ENG-123`). If not provided, you will create one.

## Steps

### Step 1: Check git status and branch

```bash
git status
git branch --show-current
git diff --stat
```

- Record the current branch name and list of changed files.
- If the branch is `main` or `staging`, **STOP** and warn the user — never commit directly to protected branches.
- If the working tree is clean (no changes), **STOP** and tell the user there is nothing to commit.

### Step 2: Run the linter

```bash
npm run lint
```

If lint errors are reported:
1. Attempt auto-fix first:
   ```bash
   npm run lint -- --fix
   ```
2. Re-read every file that still has errors and fix them manually using the Edit tool.
3. Re-run `npm run lint` until **zero errors** remain. Warnings are acceptable but errors are not.
4. Do **not** proceed to the next step until lint is clean.

### Step 3: Run the build

```bash
npm run build
```

If the build fails:
1. Read the full error output carefully.
2. Identify the root cause (TypeScript errors, missing imports, bad syntax, etc.).
3. Fix each error using the Edit tool.
4. Re-run `npm run build` after fixes.
5. Repeat until the build **succeeds with zero errors**. Do **not** proceed until the build is green.

### Step 4: Resolve or obtain a Linear ticket

**Case A — User provided a ticket ID (e.g. `ENG-123`)**

Use `mcp__plugin_linear_linear__get_issue` with the provided ID to fetch the ticket details. Confirm it exists and record:
- Ticket ID (e.g. `ENG-123`)
- Title
- Team

**Case B — No ticket ID provided**

1. Analyse the staged changes (`git diff --stat` and `git diff`) to understand what was changed and why.
2. Determine the appropriate Linear team by listing teams:
   Use `mcp__plugin_linear_linear__list_teams` to get available teams. If there is only one, use it. If there are multiple, pick the most relevant one or ask the user.
3. Create a new ticket:
   Use `mcp__plugin_linear_linear__save_issue` with:
   - `title`: A concise one-line summary of the changes (imperative mood, e.g. "Fix auth redirect loop on login page")
   - `description`: A short paragraph explaining what was changed and why, derived from the diff
   - `team`: The resolved team name or ID
   - `state`: "In Progress" (or the closest equivalent)
4. Record the newly created ticket ID (e.g. `ENG-456`).

### Step 5: Compose the commit message

The commit message **must** follow this format:

```
<TICKET-ID>: <short imperative summary>

<body — what changed and why, 2-5 sentences>

Co-Authored-By: Claude Sonnet 4.6 <noreply@anthropic.com>
```

Rules:
- The first line must start with the ticket ID followed by a colon and space.
- The summary line must be ≤ 72 characters total.
- The body must explain the *why*, not just the *what*.
- Never include `git add -A` or `.env` files.

Example:
```
ENG-123: Add dark mode toggle to settings page

Users requested a system-level dark mode preference. Added a toggle in
Settings > Appearance that writes to localStorage and updates the CSS
data-theme attribute. No API changes needed.

Co-Authored-By: Claude Sonnet 4.6 <noreply@anthropic.com>
```

### Step 6: Stage and commit

Stage only the changed application files (never `.env`, secrets, or lock files unless the user specifically asks):

```bash
git add <file1> <file2> ...
```

Then commit using a heredoc so multi-line messages are preserved correctly:

```bash
git commit -m "$(cat <<'EOF'
<TICKET-ID>: <short summary>

<body>

Co-Authored-By: Claude Sonnet 4.6 <noreply@anthropic.com>
EOF
)"
```

Record the resulting commit hash from the output (the short SHA shown after `[branch <hash>]`).

### Step 7: Push to remote

```bash
git push -u origin <branch-name>
```

If the push is rejected because the remote has new commits, run:
```bash
git pull --rebase origin <branch-name>
```
then retry the push. Never force-push without explicit user confirmation.

Record the remote URL and confirm the push succeeded.

### Step 8: Comment on the Linear ticket

Use `mcp__plugin_linear_linear__create_comment` on the ticket ID with a structured Markdown body:

```markdown
## Commit pushed to remote

**Branch:** `<branch-name>`
**Commit:** `<full-commit-hash>`
**Ticket:** <TICKET-ID>

### Files changed
| File | Change type |
|------|-------------|
| `src/pages/example/index.tsx` | Modified |
| `src/components/ui/Button.tsx` | Modified |
| `src/hooks/useExample.ts` | Added |

### Summary of changes
<2-4 sentences explaining what was done and why, referencing the specific files above>

### Pre-commit checks
- Lint: ✅ Passed
- Build: ✅ Passed

🤖 Committed via Claude Code
```

Replace placeholder values with the real data collected in previous steps. The "Change type" column should reflect: Added, Modified, Deleted, or Renamed.

### Step 9: Report to the user

After the comment is posted, output a final status summary:

```
✅ Linear Commit Workflow Complete

Ticket:   <TICKET-ID> — <ticket title>
Branch:   <branch-name>
Commit:   <short-hash> <commit summary line>
Files:    <count> file(s) changed
Comment:  Posted to <TICKET-ID>

Pre-commit checks: Lint ✅  Build ✅
```

---

## Error handling

| Situation | Action |
|-----------|--------|
| On `main` or `staging` | Stop immediately, warn user |
| Lint errors that cannot be auto-fixed | Fix manually with Edit tool; do not proceed until clean |
| Build errors | Fix manually; do not proceed until green |
| Linear API error creating ticket | Report the error and ask the user for a ticket ID manually |
| Push rejected | Pull-rebase and retry once; if still failing, report to user |
| Push force required | Always ask for explicit user confirmation before `--force` |

## Important rules

- **Never skip the lint or build step.** Both must pass before any commit is made.
- **Never commit sensitive files** (`.env`, `*.pem`, credential files, API keys).
- **Always prefix the commit with the ticket ID.** This is a hard company requirement.
- **Always post a comment on the Linear ticket** after a successful push.
- Stage specific files by name — never use `git add -A` or `git add .` blindly.
- If the user provides a ticket ID, use it. Never create a duplicate ticket.
- The comment body should be informative enough that a teammate can understand what changed without reading the diff.
