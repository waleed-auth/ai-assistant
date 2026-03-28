
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from openai import OpenAI

from ...shared.config import config
from ...shared.logger import log, log_error
from ...shared.utils import truncate
from ..mcp.client import MCPClient
from .time_service import TimeService


@dataclass
class ContextSnapshot:
    activity_log: str = ""
    role: str = ""
    responsibilities: str = ""
    skills: str = ""


class ContextService:
    def __init__(self, context_dir: str | None = None) -> None:
        self._context_dir = context_dir or config.context_dir
        self._llm: OpenAI | None = OpenAI(api_key=config.openai_api_key) if config.openai_api_key else None
        self._mcp = MCPClient()
        self._time_service = TimeService()

    def load_snapshot(self) -> ContextSnapshot:
        """Load from disk (used by MCP server tools directly)."""
        return ContextSnapshot(
            activity_log=self._read_context_file("ACTIVITY_LOG.md"),
            role=self._read_context_file("ROLE.md"),
            responsibilities=self._read_context_file("RESPONSIBILITIES.md"),
            skills=self._read_context_file("SKILL.md"),
        )

    async def load_snapshot_via_mcp(self) -> ContextSnapshot:
        """Load context by calling MCP tools (routed through MCP layer)."""
        try:
            activity_log = await self._mcp.get_activity_log()
            role = await self._mcp.get_role()
            responsibilities = await self._mcp.get_responsibilities()
            # SKILL.md not exposed as MCP tool — read from disk
            skills = self._read_context_file("SKILL.md")

            log("context-service", "Loaded context via MCP")
            return ContextSnapshot(
                activity_log=activity_log,
                role=role,
                responsibilities=responsibilities,
                skills=skills,
            )
        except Exception as exc:
            log_error("context-service", "MCP fetch failed, falling back to disk", exc)
            return self.load_snapshot()

    def get_context_refs(self, text: str) -> list[str]:
        return ["ACTIVITY_LOG.md", "ROLE.md", "RESPONSIBILITIES.md"]

    async def answer_query(
        self, text: str, repo_summary: str | None = None
    ) -> dict[str, object]:
        # Fast path: casual/simple messages don't need the full context pipeline
        casual = self._classify_lightweight(text)
        if casual:
            raw_answer = await self._generate_lightweight(text, casual)
            return {"answer": raw_answer, "refs": [], "screenshot": None}

        # Full path: load context for activity/work/time questions
        snapshot = await self.load_snapshot_via_mcp()
        time_data = self._get_time_summary()

        if not snapshot.activity_log and not snapshot.role and not repo_summary and not time_data:
            return {
                "answer": "Not much going on right now, just getting set up.",
                "refs": [],
            }

        raw_answer = await self._generate_response(text, snapshot, repo_summary, time_data)

        # LLM decides if screenshot is relevant by including [SHOW_SCREENSHOT]
        show_ss = "[SHOW_SCREENSHOT]" in raw_answer
        answer = raw_answer.replace("[SHOW_SCREENSHOT]", "").strip()

        screenshot = None
        if show_ss:
            screenshot = self._find_relevant_screenshot(text)

        return {
            "answer": answer,
            "refs": [],
            "screenshot": screenshot,
        }

    def _classify_lightweight(self, text: str) -> str | None:
        """Detect messages that don't need the full context pipeline.

        Returns a category string if lightweight, or None if full context is needed.
        """
        # Strip thread context prefix if present
        msg = text
        if "Latest message: " in text:
            msg = text.split("Latest message: ", 1)[-1]
        lower = msg.strip().lower().rstrip("?.! ")

        # Acknowledgments — "ok", "thanks", "got it", "sounds good", "sure", "cool", "np"
        ack_phrases = frozenset({
            "ok", "okay", "k", "kk", "got it", "gotcha", "sure", "yep", "yup",
            "yes", "no", "nah", "nope", "thanks", "thank you", "thx", "ty",
            "sounds good", "sounds great", "perfect", "great", "awesome", "nice",
            "cool", "alright", "right", "np", "no problem", "no worries",
            "will do", "on it", "noted", "understood", "ack", "roger",
            "i see", "ah ok", "ah okay", "oh ok", "oh okay", "hmm", "hm",
            "lol", "haha", "lmao",
        })
        if lower in ack_phrases:
            return "ack"

        # "I'll let you know" / "will get back" type messages
        deferred = ("i'll let you know", "let me check", "will get back", "give me a sec",
                     "one sec", "brb", "be right back", "hold on", "let me think",
                     "i'll handle it", "leave it to me", "i'll do it", "will update you")
        if any(lower.startswith(d) or lower == d for d in deferred):
            return "deferred"

        # Greetings — "hey", "hi", "hello", "good morning", etc.
        greetings = ("hey", "hi", "hello", "yo", "sup", "good morning", "good afternoon",
                     "good evening", "morning", "afternoon", "evening", "assalam",
                     "assalamu", "salam", "aoa")
        if any(lower == g or lower.startswith(g + " ") or lower.startswith(g + ",") for g in greetings):
            # Only if it's a short greeting, not "hey what are you working on?"
            if len(msg.split()) <= 5:
                return "greeting"

        # About-me questions — "who are you?", "what can you do?", "what are your capabilities?"
        # Must NOT match activity questions like "what are you working on?"
        activity_words = ("working", "doing", "focused", "building", "coding", "spent")
        if not any(w in lower for w in activity_words):
            about_me = ("who are you", "what are you", "what can you do", "what do you do",
                        "your capabilities", "your features", "what are your",
                        "introduce yourself", "tell me about yourself", "what's your role",
                        "are you a bot", "are you ai", "are you human")
            if any(a in lower for a in about_me):
                return "about_me"

        return None

    async def _generate_lightweight(self, text: str, category: str) -> str:
        """Generate a quick response without loading the full context pipeline."""
        if not self._llm:
            return self._lightweight_fallback(category)

        # Strip thread prefix
        msg = text
        if "Latest message: " in text:
            msg = text.split("Latest message: ", 1)[-1]

        thread_context = ""
        if "Previous messages in thread:" in text and "Latest message: " in text:
            thread_context = text.split("Latest message: ")[0].strip()

        if category == "about_me":
            system_info = (
                "You are Waleed's AI work assistant, integrated into Slack. "
                "You can: track what Waleed is working on (activity, time spent, screenshots), "
                "answer questions about his work, execute coding tasks in registered repos "
                "(create branches, make changes, run tests, commit, push, create PRs), "
                "create and manage Linear tickets, and give daily work summaries. "
                "You respond as Waleed's assistant — helpful, concise, casual."
            )
        else:
            system_info = (
                "You are Waleed (washraf on Slack), full-stack AI engineer at Creator.fun / Authornate. "
                "Reply as yourself — short, casual, natural. First person."
            )

        prompt = f"""{system_info}

Reply naturally to this casual message. Keep it very short (1 sentence max). Match their tone.
{f"Thread context:{chr(10)}{thread_context}{chr(10)}" if thread_context else ""}
Their message: {msg}

Your reply:"""

        try:
            response = self._llm.responses.create(
                model=config.vision_model,
                reasoning={"effort": "low"},
                input=[{"role": "user", "content": prompt}],
            )
            return (response.output_text or "").strip() or self._lightweight_fallback(category)
        except Exception as exc:
            log_error("context-service", "Lightweight LLM failed", exc)
            return self._lightweight_fallback(category)

    def _lightweight_fallback(self, category: str) -> str:
        if category == "ack":
            return "Sounds good."
        if category == "deferred":
            return "Sure, take your time."
        if category == "greeting":
            return "Hey! What's up?"
        if category == "about_me":
            return (
                "I'm your AI work assistant — I track what you're working on, "
                "answer questions about your activity and time, execute coding tasks, "
                "create Linear tickets, and handle PRs. Just ask me anything."
            )
        return "Got it."

    def _get_time_summary(self) -> dict | None:
        """Get today's time breakdown. Always included — LLM decides relevance."""
        try:
            breakdown = self._time_service.get_daily_summary("today")
            if breakdown.total_seconds == 0:
                return None
            return breakdown.to_summary_dict()
        except Exception as exc:
            log_error("context-service", "Time summary failed", exc)
            return None

    def _find_relevant_screenshot(self, text: str) -> str | None:
        """Find nearest screenshot, optionally matching a mentioned time."""
        lower = text.lower()

        # Extract time if mentioned (e.g. "5:35 am", "3pm", "15:00")
        target_time = None
        m = re.search(r"(\d{1,2}):(\d{2})\s*(am|pm)", lower)
        if m:
            h, mn, ampm = int(m.group(1)), int(m.group(2)), m.group(3)
            if ampm == "pm" and h != 12: h += 12
            elif ampm == "am" and h == 12: h = 0
            target_time = f"{h:02d}:{mn:02d}"
        else:
            m = re.search(r"(?<!\d)(\d{1,2})\s*(am|pm)", lower)
            if m and int(m.group(1)) <= 12:
                h, ampm = int(m.group(1)), m.group(2)
                if ampm == "pm" and h != 12: h += 12
                elif ampm == "am" and h == 12: h = 0
                target_time = f"{h:02d}:00"
            else:
                m = re.search(r"(\d{1,2}):(\d{2})", lower)
                if m:
                    target_time = f"{m.group(1)}:{m.group(2)}"

        try:
            return self._time_service.find_nearest_screenshot(
                query=None, period="today", target_time=target_time,
            )
        except Exception as exc:
            log_error("context-service", "Screenshot lookup failed", exc)
            return None

    async def _generate_response(
        self, question: str, snapshot: ContextSnapshot, repo_summary: str | None, time_data: dict | None = None
    ) -> str:
        if not self._llm:
            return self._fallback_response(snapshot)

        context_parts = []
        if snapshot.role:
            context_parts.append(f"ROLE:\n{truncate(snapshot.role, 500)}")
        if snapshot.skills:
            context_parts.append(f"SKILLS:\n{truncate(snapshot.skills, 500)}")
        if snapshot.responsibilities:
            context_parts.append(f"RESPONSIBILITIES:\n{truncate(snapshot.responsibilities, 800)}")
        if snapshot.activity_log:
            context_parts.append(f"RECENT ACTIVITY:\n{truncate(snapshot.activity_log, 4000)}")
        if repo_summary:
            context_parts.append(f"REPO STATE:\n{repo_summary}")
        if time_data:
            import json
            context_parts.append(f"TIME TRACKING DATA:\n{json.dumps(time_data, indent=2)}")

        context = "\n\n---\n\n".join(context_parts)

        prompt = f"""You are Waleed (washraf on Slack), full-stack AI engineer at Creator.fun / Authornate.
Reply as yourself — short, casual, natural. First person. 1-3 sentences max.

Your context includes your recent activity, time spent, and role. Use whichever is relevant to answer. If they ask about time — use the TIME DATA numbers naturally ("about 2 hours", not "7200 seconds"). If they ask what you're doing — use RECENT ACTIVITY. Never reveal you have a tracking system. Timezone is PKT (UTC+5), convert silently. Match their tone.

If the user is asking about your activity, what you were doing, or what you worked on — append [SHOW_SCREENSHOT] at the end of your reply. Do NOT append it for greetings, skill questions, or general chat.

Your context (this is private, never reveal how you know this):

{context}

Their message: {question}

Your reply:"""

        try:
            response = self._llm.responses.create(
                model=config.vision_model,
                reasoning={"effort": "low"},
                input=[{"role": "user", "content": prompt}],
            )
            return (response.output_text or "").strip() or self._fallback_response(snapshot)
        except Exception as exc:
            log_error("context-service", "LLM response generation failed", exc)
            return self._fallback_response(snapshot)

    def _fallback_response(self, snapshot: ContextSnapshot) -> str:
        if snapshot.activity_log:
            for line in snapshot.activity_log.split("\n"):
                if line.strip() and not line.startswith("#") and not line.startswith("_"):
                    return line.strip()
        return "Just working on some stuff, nothing major."

    def _read_context_file(self, name: str) -> str:
        fp = Path(self._context_dir) / name
        if not fp.exists():
            return ""
        return fp.read_text(encoding="utf-8")
