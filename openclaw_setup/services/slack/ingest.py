from __future__ import annotations

import json
import re

import httpx
from slack_bolt.async_app import AsyncApp
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler

from ...shared.config import config, ensure_runtime_dirs
from ...shared.db import WorkflowDatabase
from ...shared.logger import log, log_error
from ...shared.types import SlackEventEnvelope
from .client import SlackNotifier


async def start_slack_ingest() -> None:
    ensure_runtime_dirs()
    db = WorkflowDatabase()
    notifier = SlackNotifier()

    # Use user token for the app so events come as you
    token = config.slack_user_token or config.slack_bot_token

    app = AsyncApp(
        token=token,
        signing_secret=config.slack_signing_secret,
    )

    # Get your own user ID so we can filter out our own messages
    auth = await app.client.auth_test(token=token)
    my_user_id = auth.get("user_id", "")
    log("slack-ingest", f"Authenticated as user: {my_user_id}")

    @app.event("message")
    async def handle_message(event: dict, body: dict) -> None:
        # Skip our own messages, bot messages, and message subtypes (edits, etc.)
        if event.get("subtype") or event.get("bot_id"):
            return
        if event.get("user") == my_user_id:
            return

        user = event.get("user")
        if not user:
            return

        # Listen to DMs and mentions
        is_dm = event.get("channel_type") == "im"
        mentioned = f"<@{my_user_id}>" in (event.get("text") or "")
        if not is_dm and not mentioned:
            return

        event_id = body.get("event_id", "")
        if db.has_slack_event(event_id):
            return

        cleaned_text = (event.get("text") or "").replace(f"<@{my_user_id}>", "").strip()
        files = event.get("files") or []
        envelope = SlackEventEnvelope(
            event_id=event_id,
            user_id=user,
            channel_id=event["channel"],
            thread_ts=event.get("thread_ts") or event["ts"],
            message_ts=event["ts"],
            text=cleaned_text,
            attachments=[
                {
                    "id": f.get("id"),
                    "name": f.get("name"),
                    "mimetype": f.get("mimetype"),
                    "url_private": f.get("url_private"),
                    "permalink": f.get("permalink"),
                }
                for f in files
            ],
            raw_event=body,
        )

        db.insert_slack_event(envelope)
        log("slack-ingest", f"Received message from {user} in {event['channel']}: {cleaned_text[:80]}")

        # No acknowledgement message — we're impersonating the user

        # Forward to workflow orchestrator
        async with httpx.AsyncClient() as client:
            await client.post(
                f"{config.app_base_url}/internal/slack/events",
                json=envelope.model_dump(),
            )

    @app.action(re.compile(r"approval_(approve|reject)"))
    async def handle_approval(ack, body, action) -> None:  # type: ignore[no-untyped-def]
        await ack()
        value = json.loads(action.get("value", "{}"))
        if not value.get("approval_id") or not value.get("decision"):
            return

        async with httpx.AsyncClient() as client:
            await client.post(
                f"{config.app_base_url}/internal/slack/approvals",
                json={
                    "approval_id": value["approval_id"],
                    "decision": value["decision"],
                    "user_id": body["user"]["id"],
                },
            )

    @app.error
    async def handle_error(error) -> None:  # type: ignore[no-untyped-def]
        log_error("slack-ingest", "Slack app error", error)

    # Use Socket Mode (connects via websocket, no public URL needed)
    handler = AsyncSocketModeHandler(app, config.slack_app_token)
    log("slack-ingest", "Starting Socket Mode listener for Creator.fun...")
    await handler.start_async()
