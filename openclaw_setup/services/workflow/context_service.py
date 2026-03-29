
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
        target_time = self._extract_target_time(text)

        # For "current" queries with no explicit time, use the very latest screenshot
        if not target_time and self._is_current_query(text):
            target_time = None  # find_nearest_screenshot returns most recent when no target

        try:
            return self._time_service.find_nearest_screenshot(
                query=None, period="today", target_time=target_time,
            )
        except Exception as exc:
            log_error("context-service", "Screenshot lookup failed", exc)
            return None

    def _is_current_query(self, text: str) -> bool:
        """Detect if the user is asking about current/live activity."""
        lower = text.lower()
        # "what are you doing", "what am I working on", "currently", "right now"
        current_phrases = (
            "right now", "currently", "at the moment", "rn",
            "what are you doing", "what am i doing", "what i am doing",
            "what are you working", "what am i working", "what i am working",
            "what's going on", "what you doing", "what u doing",
            "doing right now", "working on now", "up to now",
        )
        return any(p in lower for p in current_phrases)

    def _get_current_events(self) -> str | None:
        """Fetch the most recent raw events (last 3 minutes) for live activity."""
        from datetime import datetime, timedelta, timezone as tz
        _PKT = tz(timedelta(hours=5))

        try:
            now = datetime.now(tz.utc)
            start = now - timedelta(minutes=3)
            events = self._time_service._load_events(start, now)
            if not events:
                return None
            return self._format_events_for_llm(events, "CURRENT ACTIVITY (what is happening right now)", _PKT)
        except Exception:
            return None

    def _get_events_near_time(self, text: str) -> str | None:
        """If the user asks about a specific time, fetch raw events around that time.

        Returns a formatted string of events, or None if no time mentioned.
        """
        from datetime import datetime, timedelta, timezone as tz
        _PKT = tz(timedelta(hours=5))

        target_time = self._extract_target_time(text)
        if not target_time:
            return None

        try:
            h, m = int(target_time.split(":")[0]), int(target_time.split(":")[1])
            today_pkt = datetime.now(tz.utc).astimezone(_PKT).date()
            target_dt = datetime.combine(today_pkt, datetime.min.time().replace(hour=h, minute=m), tzinfo=_PKT).astimezone(tz.utc)

            # Load events in a 10-minute window around the target time
            start = target_dt - timedelta(minutes=5)
            end = target_dt + timedelta(minutes=5)
            events = self._time_service._load_events(start, end)

            if not events:
                return None

            return self._format_events_for_llm(events, f"EVENTS AROUND {h:02d}:{m:02d} PKT (what was actually happening)", _PKT)
        except Exception:
            return None

    def _format_events_for_llm(self, events: list[dict], header: str, pkt_tz) -> str | None:
        """Aggregate raw events into a concise summary for the LLM.

        Instead of listing every rapid window switch, groups consecutive
        same-app events and shows time ranges with unique window titles.
        """
        from datetime import timezone as tz

        # Noise apps to skip
        noise = {"system", "UserNotificationCenter", "loginwindow", "SystemUIServer", "Spotlight"}

        # Deduplicate first
        seen: set[str] = set()
        deduped: list[dict] = []
        for e in events:
            app = e.get("app_name", "?")
            if app in noise:
                continue
            title = e.get("window_title") or ""
            ts_str = e.get("timestamp", "")
            key = f"{ts_str}|{app}|{title}"
            if key not in seen:
                seen.add(key)
                deduped.append(e)

        if not deduped:
            return None

        # Group consecutive same-app events
        groups: list[dict] = []
        for e in deduped:
            app = e.get("app_name", "?")
            title = e.get("window_title") or ""
            dt = e["_parsed_ts"].astimezone(pkt_tz)
            has_ss = bool(e.get("screenshot_path"))

            if groups and groups[-1]["app"] == app:
                g = groups[-1]
                g["end"] = dt
                if title and title not in g["titles"]:
                    g["titles"].append(title)
                if has_ss:
                    g["has_screenshot"] = True
            else:
                groups.append({
                    "app": app,
                    "start": dt,
                    "end": dt,
                    "titles": [title] if title else [],
                    "has_screenshot": has_ss,
                })

        # Format grouped events (concise)
        lines = [f"{header}:"]
        for g in groups[-20:]:  # Cap at 20 groups
            time_str = g["start"].strftime("%H:%M:%S")
            if g["start"] != g["end"]:
                time_str += f"-{g['end'].strftime('%H:%M:%S')}"

            # Summarize titles — show up to 2 unique, truncated
            title_strs = []
            for t in g["titles"][:2]:
                # Clean up long titles
                cleaned = t[:100].rstrip(" -–—")
                title_strs.append(cleaned)
            if len(g["titles"]) > 2:
                title_strs.append(f"+{len(g['titles']) - 2} more")

            title_part = " | ".join(title_strs) if title_strs else "(no title)"
            ss_marker = " [screenshot]" if g["has_screenshot"] else ""
            lines.append(f"  {time_str} {g['app']} — {title_part}{ss_marker}")

        return "\n".join(lines) if len(lines) > 1 else None

    def _extract_target_time(self, text: str) -> str | None:
        """Extract HH:MM (24h PKT) from user message. Same logic as _find_relevant_screenshot."""
        lower = text.lower()
        m = re.search(r"(\d{1,2}):(\d{2})\s*(am|pm)", lower)
        if m:
            h, mn, ampm = int(m.group(1)), int(m.group(2)), m.group(3)
            if ampm == "pm" and h != 12: h += 12
            elif ampm == "am" and h == 12: h = 0
            return f"{h:02d}:{mn:02d}"

        m = re.search(r"(?<!\d)(\d{1,2})\s*(am|pm)", lower)
        if m and int(m.group(1)) <= 12:
            h, ampm = int(m.group(1)), m.group(2)
            if ampm == "pm" and h != 12: h += 12
            elif ampm == "am" and h == 12: h = 0
            return f"{h:02d}:00"

        m = re.search(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)", lower)
        if m:
            h, mn = int(m.group(1)), int(m.group(2))
            if h <= 12 and h != 0:
                h += 12
            return f"{h:02d}:{mn:02d}"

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

        # Priority: specific time > current activity > activity log
        has_live_events = False
        events_near = self._get_events_near_time(question)
        if events_near:
            context_parts.append(events_near)
            has_live_events = True
        elif self._is_current_query(question):
            current = self._get_current_events()
            if current:
                context_parts.append(current)
                has_live_events = True

        # Only include ACTIVITY_LOG when we don't have live event data
        if not has_live_events:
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

IMPORTANT: If "EVENTS AROUND" or "CURRENT ACTIVITY" data is present below, it shows the EXACT apps and windows that were open. Base your answer ONLY on those events. Read the app names and window titles literally:
- "Google Chrome — (88) Mercedes W211 Owner Review ... - YouTube" → watching a YouTube video about Mercedes W211
- "Code — context_service.py — ai-assistant-openclaw" → editing context_service.py in VS Code
- "Slack — channel-name" → chatting on Slack in that channel
Do NOT rephrase these as generic "working on code" — be specific about what the window titles say.

If no live event data is present, use RECENT ACTIVITY for general questions. For time questions, use TIME DATA numbers naturally ("about 2 hours", not "7200 seconds"). Never reveal you have a tracking system. Timezone is PKT (UTC+5), convert silently. Match their tone.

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
