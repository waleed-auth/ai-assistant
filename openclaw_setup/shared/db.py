from __future__ import annotations

import json
import sqlite3

from .config import config
from .types import (
    ApprovalTicket,
    SlackEventEnvelope,
    TaskRun,
    WorkflowRequest,
    WorkflowState,
)
from .utils import format_iso_now, safe_json_parse


class WorkflowDatabase:
    def __init__(self) -> None:
        self._conn = sqlite3.connect(config.db_path)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.row_factory = sqlite3.Row
        self._migrate()

    def _migrate(self) -> None:
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS slack_events (
                event_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                thread_ts TEXT NOT NULL,
                message_ts TEXT NOT NULL,
                text TEXT NOT NULL,
                attachments_json TEXT NOT NULL,
                raw_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS workflow_requests (
                request_id TEXT PRIMARY KEY,
                event_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                repo_id TEXT,
                risk_level TEXT NOT NULL,
                raw_text TEXT NOT NULL,
                state TEXT NOT NULL,
                thread_context_json TEXT NOT NULL,
                user_context_refs_json TEXT NOT NULL,
                policy_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS approvals (
                approval_id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                thread_ts TEXT NOT NULL,
                reason TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                status TEXT NOT NULL,
                message_ts TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS task_runs (
                run_id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL,
                state TEXT NOT NULL,
                openclaw_session_id TEXT,
                result_ref TEXT,
                output_json TEXT NOT NULL,
                started_at TEXT NOT NULL,
                completed_at TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS pr_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                repo_id TEXT NOT NULL,
                pr_url TEXT NOT NULL,
                pr_number INTEGER,
                branch TEXT NOT NULL,
                base_branch TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS scheduled_reports (
                report_key TEXT NOT NULL,
                report_date TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                PRIMARY KEY (report_key, report_date)
            );
        """)
        self._conn.commit()

    # ── Slack events ──

    def has_slack_event(self, event_id: str) -> bool:
        row = self._conn.execute(
            "SELECT event_id FROM slack_events WHERE event_id = ?", (event_id,)
        ).fetchone()
        return row is not None

    def insert_slack_event(self, envelope: SlackEventEnvelope) -> None:
        self._conn.execute(
            """INSERT INTO slack_events
               (event_id, user_id, channel_id, thread_ts, message_ts, text, attachments_json, raw_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                envelope.event_id,
                envelope.user_id,
                envelope.channel_id,
                envelope.thread_ts,
                envelope.message_ts,
                envelope.text,
                json.dumps([a.model_dump() for a in envelope.attachments]),
                json.dumps(envelope.raw_event),
                format_iso_now(),
            ),
        )
        self._conn.commit()

    def get_slack_event(self, event_id: str) -> SlackEventEnvelope | None:
        row = self._conn.execute(
            "SELECT * FROM slack_events WHERE event_id = ?", (event_id,)
        ).fetchone()
        if not row:
            return None
        return SlackEventEnvelope(
            event_id=row["event_id"],
            user_id=row["user_id"],
            channel_id=row["channel_id"],
            thread_ts=row["thread_ts"],
            message_ts=row["message_ts"],
            text=row["text"],
            attachments=safe_json_parse(row["attachments_json"], []),
            raw_event=safe_json_parse(row["raw_json"], {}),
        )

    def get_thread_messages(self, channel_id: str, thread_ts: str, limit: int = 20) -> list[str]:
        rows = self._conn.execute(
            """SELECT text FROM slack_events
               WHERE channel_id = ? AND thread_ts = ?
               ORDER BY created_at DESC LIMIT ?""",
            (channel_id, thread_ts, limit),
        ).fetchall()
        return [row["text"] for row in reversed(rows)]

    # ── Workflow requests ──

    def create_workflow_request(self, request: WorkflowRequest) -> None:
        now = format_iso_now()
        self._conn.execute(
            """INSERT INTO workflow_requests
               (request_id, event_id, kind, repo_id, risk_level, raw_text, state,
                thread_context_json, user_context_refs_json, policy_json, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                request.request_id,
                request.event_id,
                request.kind.value,
                request.repo_id,
                request.risk_level.value,
                request.raw_text,
                request.state.value,
                json.dumps(request.thread_context),
                json.dumps(request.user_context_refs),
                json.dumps(request.policy_json),
                now,
                now,
            ),
        )
        self._conn.commit()

    def update_workflow_request_state(
        self, request_id: str, state: WorkflowState, policy_json: dict | None = None
    ) -> None:
        self._conn.execute(
            """UPDATE workflow_requests
               SET state = ?, policy_json = COALESCE(?, policy_json), updated_at = ?
               WHERE request_id = ?""",
            (
                state.value,
                json.dumps(policy_json) if policy_json else None,
                format_iso_now(),
                request_id,
            ),
        )
        self._conn.commit()

    def get_workflow_request(self, request_id: str) -> WorkflowRequest | None:
        row = self._conn.execute(
            "SELECT * FROM workflow_requests WHERE request_id = ?", (request_id,)
        ).fetchone()
        if not row:
            return None
        return WorkflowRequest(
            request_id=row["request_id"],
            event_id=row["event_id"],
            kind=row["kind"],
            repo_id=row["repo_id"],
            thread_context=safe_json_parse(row["thread_context_json"], []),
            user_context_refs=safe_json_parse(row["user_context_refs_json"], []),
            risk_level=row["risk_level"],
            raw_text=row["raw_text"],
            state=row["state"],
            policy_json=safe_json_parse(row["policy_json"], {}),
        )

    # ── Approvals ──

    def create_approval(self, ticket: ApprovalTicket) -> None:
        now = format_iso_now()
        self._conn.execute(
            """INSERT INTO approvals
               (approval_id, request_id, channel_id, thread_ts, reason, expires_at, status, message_ts, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                ticket.approval_id,
                ticket.request_id,
                ticket.channel_id,
                ticket.thread_ts,
                ticket.reason,
                ticket.expires_at,
                ticket.status.value,
                ticket.message_ts,
                now,
                now,
            ),
        )
        self._conn.commit()

    def attach_approval_message(self, approval_id: str, message_ts: str) -> None:
        self._conn.execute(
            "UPDATE approvals SET message_ts = ?, updated_at = ? WHERE approval_id = ?",
            (message_ts, format_iso_now(), approval_id),
        )
        self._conn.commit()

    def resolve_approval(self, approval_id: str, status: str) -> None:
        self._conn.execute(
            "UPDATE approvals SET status = ?, updated_at = ? WHERE approval_id = ?",
            (status, format_iso_now(), approval_id),
        )
        self._conn.commit()

    def get_approval(self, approval_id: str) -> ApprovalTicket | None:
        row = self._conn.execute(
            "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
        ).fetchone()
        if not row:
            return None
        return ApprovalTicket(
            approval_id=row["approval_id"],
            request_id=row["request_id"],
            channel_id=row["channel_id"],
            thread_ts=row["thread_ts"],
            reason=row["reason"],
            expires_at=row["expires_at"],
            status=row["status"],
            message_ts=row["message_ts"],
        )

    # ── Task runs ──

    def create_task_run(self, run: TaskRun, output_json: dict | None = None) -> None:
        now = format_iso_now()
        self._conn.execute(
            """INSERT INTO task_runs
               (run_id, request_id, state, openclaw_session_id, result_ref, output_json, started_at, completed_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run.run_id,
                run.request_id,
                run.state.value,
                run.openclaw_session_id,
                run.result_ref,
                json.dumps(output_json or {}),
                run.started_at,
                run.completed_at,
                now,
            ),
        )
        self._conn.commit()

    def update_task_run(
        self,
        run_id: str,
        state: WorkflowState,
        *,
        openclaw_session_id: str | None = None,
        result_ref: str | None = None,
        output_json: dict | None = None,
        completed_at: str | None = None,
    ) -> None:
        self._conn.execute(
            """UPDATE task_runs
               SET state = ?,
                   openclaw_session_id = COALESCE(?, openclaw_session_id),
                   result_ref = COALESCE(?, result_ref),
                   output_json = CASE WHEN ? IS NULL THEN output_json ELSE ? END,
                   completed_at = COALESCE(?, completed_at),
                   updated_at = ?
               WHERE run_id = ?""",
            (
                state.value,
                openclaw_session_id,
                result_ref,
                json.dumps(output_json) if output_json else None,
                json.dumps(output_json) if output_json else None,
                completed_at,
                format_iso_now(),
                run_id,
            ),
        )
        self._conn.commit()

    def record_pr(
        self, run_id: str, repo_id: str, pr_url: str, pr_number: int | None, branch: str, base_branch: str
    ) -> None:
        self._conn.execute(
            """INSERT INTO pr_records (run_id, repo_id, pr_url, pr_number, branch, base_branch, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (run_id, repo_id, pr_url, pr_number, branch, base_branch, format_iso_now()),
        )
        self._conn.commit()

    def list_pr_records_since(self, created_at: str) -> list[dict[str, object]]:
        rows = self._conn.execute(
            """SELECT run_id, repo_id, pr_url, pr_number, branch, base_branch, created_at
               FROM pr_records
               WHERE created_at >= ?
               ORDER BY created_at ASC""",
            (created_at,),
        ).fetchall()
        return [
            {
                "run_id": row["run_id"],
                "repo_id": row["repo_id"],
                "pr_url": row["pr_url"],
                "pr_number": row["pr_number"],
                "branch": row["branch"],
                "base_branch": row["base_branch"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    # ── Scheduled reports ──

    def has_scheduled_report(self, report_key: str, report_date: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM scheduled_reports WHERE report_key = ? AND report_date = ?",
            (report_key, report_date),
        ).fetchone()
        return row is not None

    def mark_scheduled_report_sent(self, report_key: str, report_date: str) -> None:
        self._conn.execute(
            """INSERT OR REPLACE INTO scheduled_reports (report_key, report_date, sent_at)
               VALUES (?, ?, ?)""",
            (report_key, report_date, format_iso_now()),
        )
        self._conn.commit()
