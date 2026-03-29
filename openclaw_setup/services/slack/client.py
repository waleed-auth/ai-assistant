from __future__ import annotations

import json
from pathlib import Path

from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from ...shared.config import config
from ...shared.logger import log, log_error
from ...shared.utils import truncate


class SlackNotifier:
    """Sends messages using the user token (xoxp-) so they appear as you."""

    def __init__(self) -> None:
        # Prefer user token (messages appear as you) over bot token
        token = config.slack_user_token or config.slack_bot_token
        self._client = AsyncWebClient(token=token)
        # Use the same (user) token for file uploads
        self._upload_client = self._client

    async def post_thread_update(
        self, channel_id: str, thread_ts: str, text: str, blocks: list | None = None
    ) -> str | None:
        response = await self._client.chat_postMessage(
            channel=channel_id,
            thread_ts=thread_ts,
            text=truncate(text, 3000),
            blocks=blocks,
        )
        return response.get("ts")

    async def post_message(self, channel_id: str, text: str, blocks: list | None = None) -> str | None:
        """Post a new message to a channel (not a thread reply)."""
        response = await self._client.chat_postMessage(
            channel=channel_id,
            text=truncate(text, 3000),
            blocks=blocks,
        )
        return response.get("ts")

    async def post_direct_message_to_user(self, user_id: str, text: str) -> str | None:
        response = await self._client.conversations_open(users=user_id)
        channel = (response.get("channel") or {}).get("id")
        if not channel:
            raise RuntimeError(f"Could not open DM channel for Slack user {user_id}")
        return await self.post_message(channel, text)

    async def post_acknowledgement(self, channel_id: str, thread_ts: str) -> str | None:
        # No acknowledgement when impersonating — that would be suspicious
        return None

    async def post_unauthorized(self, channel_id: str, thread_ts: str) -> str | None:
        return await self.post_thread_update(
            channel_id, thread_ts, "This Slack workflow is restricted to its configured owner."
        )

    async def post_approval_request(
        self, channel_id: str, thread_ts: str, approval_id: str, text: str
    ) -> str | None:
        blocks = [
            {"type": "section", "text": {"type": "mrkdwn", "text": text}},
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Approve"},
                        "style": "primary",
                        "action_id": "approval_approve",
                        "value": json.dumps({"approval_id": approval_id, "decision": "approved"}),
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Reject"},
                        "style": "danger",
                        "action_id": "approval_reject",
                        "value": json.dumps({"approval_id": approval_id, "decision": "rejected"}),
                    },
                ],
            },
        ]
        return await self.post_thread_update(channel_id, thread_ts, text, blocks)

    async def post_thread_with_screenshot(
        self, channel_id: str, thread_ts: str, text: str, screenshot_path: str,
    ) -> str | None:
        """Post a text reply and upload a screenshot into the same thread."""
        # Post the text message first
        msg_ts = await self.post_thread_update(channel_id, thread_ts, text)

        # Upload the screenshot into the thread using bot token
        fp = Path(screenshot_path)
        log("slack-notifier", f"Attempting screenshot upload from {fp}")
        if fp.exists():
            try:
                await self._upload_client.files_upload_v2(
                    channel=channel_id,
                    thread_ts=thread_ts,
                    file_uploads=[
                        {
                            "file": str(fp),
                            "filename": fp.name,
                            "title": fp.stem,
                            "alt_txt": "Screenshot relevant to the Slack reply",
                        }
                    ],
                )
                log("slack-notifier", f"Screenshot uploaded: {fp.name}")
            except SlackApiError as exc:
                needed = exc.response.get("needed") if exc.response else None
                error_code = exc.response.get("error") if exc.response else "unknown_error"
                log_error("slack-notifier", f"Screenshot upload failed for {fp.name}", exc)
                await self.post_thread_update(
                    channel_id,
                    thread_ts,
                    f"I found the screenshot, but Slack blocked the upload (`{error_code}`)."
                    + (f" Missing scope: `{needed}`." if needed else ""),
                )
            except Exception as exc:
                log_error("slack-notifier", f"Screenshot upload failed for {fp.name}", exc)
        else:
            log("slack-notifier", f"Screenshot file missing, skipping upload: {fp}")

        return msg_ts

    async def update_message(self, channel_id: str, message_ts: str, text: str) -> None:
        await self._client.chat_update(
            channel=channel_id,
            ts=message_ts,
            text=truncate(text, 3000),
        )
