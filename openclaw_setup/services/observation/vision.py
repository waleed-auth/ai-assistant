from __future__ import annotations

import base64
import json
from pathlib import Path

from openai import OpenAI

from ...shared.config import config
from ...shared.logger import log, log_error


def _detect_mime_type(path: str) -> str:
    if path.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if path.endswith(".webp"):
        return "image/webp"
    return "image/png"


class VisionFallback:
    def __init__(self) -> None:
        self._client: OpenAI | None = OpenAI(api_key=config.openai_api_key) if config.openai_api_key else None

    # ── Single screenshot description ──

    async def describe_screenshot(self, path: str) -> str | None:
        if not self._client:
            return None

        mime_type = _detect_mime_type(path)
        image_b64 = base64.b64encode(Path(path).read_bytes()).decode()

        response = self._client.responses.create(
            model=config.vision_model,
            reasoning={"effort": "low"},
            input=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": (
                                "Summarize this screenshot in 1-2 concise sentences for an internal work context index. "
                                "Focus on: the application shown, what the user is doing, and any actionable text visible."
                            ),
                        },
                        {
                            "type": "input_image",
                            "image_url": f"data:{mime_type};base64,{image_b64}",
                            "detail": "auto",
                        },
                    ],
                }
            ],
        )

        return (response.output_text or "").strip() or None

    # ── Batch activity summary (single LLM call for all events) ──

    async def summarize_activity(self, events: list[dict]) -> dict | None:
        """Send a batch of activity events and get back a structured day summary.

        Returns a dict with keys:
        - "event_summaries": list of {timestamp, summary} for each event
        - "day_summary": high-level paragraph of the day
        - "active_projects": list of {name, description, interaction_count}
        - "role_observations": list of observed role traits
        """
        if not self._client or not events:
            return None

        # Build a compact representation of events for the LLM
        compact_events = []
        for ev in events:
            entry = f"[{ev.get('timestamp', '?')}] {ev.get('app_name', '?')}"
            if ev.get("window_title"):
                entry += f" — {ev['window_title']}"
            if ev.get("url"):
                entry += f" ({ev['url']})"
            if ev.get("summary_text"):
                entry += f" | Already summarized: {ev['summary_text']}"
            compact_events.append(entry)

        events_block = "\n".join(compact_events[-100:])  # Limit to latest 100

        prompt = f"""You are analyzing a user's desktop activity log for an internal work context system.

Here are the recent activity events (app switches, window focuses):

{events_block}

Respond with ONLY valid JSON (no markdown, no code fences) in this exact format:
{{
  "event_summaries": [
    {{"timestamp": "<timestamp>", "summary": "<1-sentence summary of what user was doing>"}},
    ...
  ],
  "day_summary": "<2-3 sentence high-level summary of the user's work session>",
  "active_projects": [
    {{"name": "<project name>", "description": "<what they're doing on it>", "interaction_count": <number>}},
    ...
  ],
  "role_observations": ["<observed role trait 1>", "<observed role trait 2>", ...]
}}

Rules:
- For event_summaries, write clear human-readable summaries like "Editing activitywatch poller in VS Code" not raw window titles.
- For active_projects, group related windows into real project names (not raw window titles or URLs).
- For role_observations, infer what kind of work this person does based on their apps and activity patterns.
- Deduplicate similar consecutive events into a single summary.
- Skip noise events (notifications, system settings, login screens)."""

        try:
            response = self._client.responses.create(
                model=config.vision_model,
                reasoning={"effort": "low"},
                input=[{"role": "user", "content": prompt}],
            )
            text = (response.output_text or "").strip()
            # Strip markdown code fences if present
            if text.startswith("```"):
                text = text.split("\n", 1)[1] if "\n" in text else text[3:]
            if text.endswith("```"):
                text = text[:-3].strip()
            if text.startswith("json"):
                text = text[4:].strip()
            return json.loads(text)
        except Exception as exc:
            log_error("vision", "Batch activity summary failed", exc)
            return None
