
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from openai import OpenAI

from ...shared.config import config
from ...shared.logger import log, log_error
from ...shared.utils import truncate
from ..mcp.client import MCPClient
from .time_service import ActivityMatch, TimeService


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
        latest_message = self._latest_user_message(text)
        intent = self._classify_query_intent(latest_message)

        # Fast path: casual/simple messages don't need the full context pipeline
        casual = intent if intent in {"ack", "deferred", "greeting", "about_me"} else None
        if casual:
            snapshot = None
            if casual == "about_me":
                snapshot = await self.load_snapshot_via_mcp()
            raw_answer = await self._generate_lightweight(text, casual, snapshot=snapshot)
            return {"answer": raw_answer, "refs": [], "screenshot": None}

        activity_match = self._resolve_activity_match(latest_message, intent=intent)
        if activity_match and intent in {"specific_time_activity", "current_activity"}:
            return {
                "answer": self._build_fact_based_activity_answer(latest_message, activity_match, intent),
                "refs": [],
                "screenshot": activity_match.screenshot_path,
            }

        # Full path: load context for activity/work/time questions
        snapshot = await self.load_snapshot_via_mcp()
        time_data = self._get_time_summary()

        if not snapshot.activity_log and not snapshot.role and not repo_summary and not time_data:
            return {
                "answer": "Not much going on right now, just getting set up.",
                "refs": [],
            }

        activity_context, matched_screenshot = self._resolve_activity_context(latest_message, intent=intent)
        raw_answer = await self._generate_response(
            text,
            snapshot,
            repo_summary,
            time_data,
            activity_context=activity_context,
        )

        # LLM decides if screenshot is relevant by including [SHOW_SCREENSHOT]
        show_ss = "[SHOW_SCREENSHOT]" in raw_answer
        answer = raw_answer.replace("[SHOW_SCREENSHOT]", "").strip()

        screenshot = None
        if show_ss:
            screenshot = matched_screenshot or self._find_relevant_screenshot(latest_message, intent=intent)

        return {
            "answer": answer,
            "refs": [],
            "screenshot": screenshot,
        }

    def _resolve_activity_match(self, text: str, *, intent: str | None = None) -> ActivityMatch | None:
        try:
            if self._is_current_query(text, intent=intent):
                return self._time_service.get_current_activity()
            target_times = self._extract_target_time_candidates(text)
            if target_times:
                return self._time_service.find_activity_match(
                    period=self._extract_period(text),
                    target_times=target_times,
                    query=text,
                )
        except Exception as exc:
            log_error("context-service", "Activity match resolution failed", exc)
        return None

    def _build_fact_based_activity_answer(
        self,
        text: str,
        match: ActivityMatch,
        intent: str | None,
    ) -> str:
        from datetime import timedelta, timezone as tz

        pkt_tz = tz(timedelta(hours=5))
        event_dt = match.matched_event["_parsed_ts"].astimezone(pkt_tz)
        event_time = event_dt.strftime("%-I:%M %p")
        app = match.matched_event.get("app_name", "Unknown app")
        title = (match.matched_event.get("window_title") or "").strip()

        if intent == "current_activity":
            opener = f"Right now, the latest snapshot is from {event_time}."
        else:
            requested = self._extract_target_time_candidates(text)
            requested_label = requested[0] if requested else event_time
            try:
                hour, minute = requested_label.split(":")
                requested_label = f"{int(hour) % 12 or 12}:{minute} {'PM' if int(hour) >= 12 else 'AM'}"
            except Exception:
                pass
            if match.distance_seconds <= 60:
                opener = f"Around {requested_label},"
            else:
                opener = f"Around {requested_label}, the closest snapshot I found was at {event_time}."

        main_detail = self._describe_event_short(app, title)
        nearby = self._nearby_activity_summary(match)
        parts = [opener, main_detail]
        if nearby:
            parts.append(nearby)
        return " ".join(part.strip() for part in parts if part.strip())

    def _describe_event_short(self, app: str, title: str) -> str:
        normalized = self._normalize_activity_label(app, title)
        if normalized:
            return normalized
        if not title:
            return f"{app} was active."
        if app in {"Code", "Cursor", "Codex", "Zed"}:
            return f"{app} was active on \"{title}\"."
        if app == "Google Chrome":
            return f"Chrome was active on \"{title}\"."
        if app == "Slack":
            return f"Slack was open on \"{title}\"."
        return f"{app} was active on \"{title}\"."

    def _nearby_activity_summary(self, match: ActivityMatch) -> str:
        matched_ts = match.matched_event["_parsed_ts"]
        primary_label = self._nearby_label(
            match.matched_event.get("app_name", ""),
            (match.matched_event.get("window_title") or "").strip(),
        )
        seen: set[str] = set()
        items: list[str] = []
        for event in sorted(
            match.nearby_events,
            key=lambda ev: abs((ev["_parsed_ts"] - matched_ts).total_seconds()),
        ):
            if event is match.matched_event:
                continue
            app = event.get("app_name", "")
            title = (event.get("window_title") or "").strip()
            label = self._nearby_label(app, title)
            if not app or not label or label in seen or label == primary_label:
                continue
            seen.add(label)
            items.append(label)
            if len(items) >= 2:
                break
        if not items:
            return ""
        if len(items) == 1:
            return f"I also had {items[0]} nearby."
        return f"I also had {items[0]} and {items[1]} nearby."

    def _nearby_label(self, app: str, title: str) -> str:
        normalized = self._normalize_activity_label(app, title, fragment=True)
        if normalized:
            return normalized
        if app == "Google Chrome" and title:
            return self._browser_fragment(title)
        if app == "Slack" and title:
            return "Slack open"
        if app == "Codex":
            return "Codex open"
        if title:
            return f'{app} on "{title}"'
        return app

    def _normalize_activity_label(self, app: str, title: str, *, fragment: bool = False) -> str:
        title = title.strip()
        screenshot_match = re.match(r"(screenshot_\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z\.png)\s+[—-]\s+(.+)", title)
        if screenshot_match and app in {"Code", "Cursor", "Zed"}:
            repo = screenshot_match.group(2).strip()
            if fragment:
                return f"VS Code reviewing a saved screenshot in {repo}"
            return f"I had VS Code open reviewing a saved screenshot in {repo}."

        if app in {"Code", "Cursor", "Zed"} and title:
            parts = re.split(r"\s+[—-]\s+", title)
            if len(parts) >= 2:
                file_name = parts[0].strip()
                repo = parts[-1].strip()
                if fragment:
                    return f'VS Code on "{file_name}" in {repo}'
                return f'I had VS Code open on "{file_name}" in {repo}.'

        if app == "Codex":
            return "I had Codex open." if not fragment else "Codex open"

        if app == "Slack":
            channel = title.split(" - Slack")[0].strip() if title else ""
            if channel:
                return f'I had Slack open on "{channel}".' if not fragment else f'Slack on "{channel}"'
            return "I had Slack open." if not fragment else "Slack open"

        if app == "Google Chrome" and title:
            if fragment:
                return self._browser_fragment(title)
            return self._browser_sentence(title)

        return ""

    def _browser_fragment(self, title: str) -> str:
        cleaned = self._clean_browser_title(title)
        if "youtube" in cleaned.lower():
            return f'Chrome on a YouTube video: "{cleaned}"'
        return f'Chrome on "{cleaned}"'

    def _browser_sentence(self, title: str) -> str:
        cleaned = self._clean_browser_title(title)
        if "youtube" in cleaned.lower():
            return f'I had Chrome open on a YouTube video: "{cleaned}".'
        return f'I had Chrome open on "{cleaned}".'

    def _clean_browser_title(self, title: str) -> str:
        cleaned = re.sub(r"^\(\d+\)\s*", "", title).strip()
        cleaned = cleaned.replace(" – Audio playing", "")
        for suffix in (
            " - Google Chrome – Waleed",
            " – Google Chrome – Waleed",
            " - Google Chrome",
            " – Google Chrome",
        ):
            if cleaned.endswith(suffix):
                cleaned = cleaned[: -len(suffix)].rstrip()
        return cleaned.strip()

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

    def _latest_user_message(self, text: str) -> str:
        """Extract the newest user message when thread context is embedded in the prompt text."""
        if "Latest message: " in text:
            return text.split("Latest message: ", 1)[-1].strip()
        return text.strip()

    def _classify_query_intent(self, text: str) -> str | None:
        """Use deterministic time parsing first, then LLM for ambiguous intent routing."""
        if self._extract_target_time_candidates(text):
            return "specific_time_activity"

        heuristic = self._classify_lightweight(text)
        if heuristic:
            return heuristic

        if not self._llm:
            return "current_activity" if self._is_current_query_heuristic(text) else None

        prompt = f"""Classify this Slack message into exactly one label:
- ack
- deferred
- greeting
- about_me
- current_activity
- general_activity
- other

Guidance:
- current_activity: asking what the user is doing now/currently/right now
- general_activity: asking about work/activity but not explicitly "right now"
- about_me: asking who the assistant/user is, role, capabilities, background
- ack/deferred/greeting: casual small-talk
- If a specific time is present, do not use current_activity

Return ONLY valid JSON:
{{"label":"one label","reason":"short reason"}}

Message: {text}
"""
        try:
            response = self._llm.responses.create(
                model=config.vision_model,
                reasoning={"effort": "low"},
                input=[{"role": "user", "content": prompt}],
            )
            raw = (response.output_text or "").strip()
            if raw.startswith("```"):
                raw = raw.split("\n", 1)[1] if "\n" in raw else raw[3:]
            if raw.endswith("```"):
                raw = raw[:-3].strip()
            if raw.startswith("json"):
                raw = raw[4:].strip()
            parsed = json.loads(raw)
            label = str(parsed.get("label", "")).strip().lower()
            if label in {"ack", "deferred", "greeting", "about_me", "current_activity", "general_activity", "other"}:
                return label
        except Exception as exc:
            log_error("context-service", "Query intent classification failed", exc)

        return "current_activity" if self._is_current_query_heuristic(text) else None

    async def _generate_lightweight(
        self,
        text: str,
        category: str,
        *,
        snapshot: ContextSnapshot | None = None,
    ) -> str:
        """Generate a quick response without loading the full context pipeline."""
        if not self._llm:
            return self._lightweight_fallback(category, snapshot=snapshot)

        # Strip thread prefix
        msg = text
        if "Latest message: " in text:
            msg = text.split("Latest message: ", 1)[-1]

        thread_context = ""
        if "Previous messages in thread:" in text and "Latest message: " in text:
            thread_context = text.split("Latest message: ")[0].strip()

        if category == "about_me":
            system_info = (
                "Reply to an about-me question using only the provided private context files. "
                "Do not invent identity details or capabilities that are not in the context. "
                "Keep it short, natural, and first person."
            )
        else:
            system_info = (
                "You are Waleed (washraf on Slack), full-stack AI engineer at Creator.fun / Authornate. "
                "Reply as yourself — short, casual, natural. First person."
            )

        context_block = ""
        if category == "about_me":
            snapshot = snapshot or ContextSnapshot()
            parts = []
            if snapshot.role:
                parts.append(f"ROLE:\n{truncate(snapshot.role, 700)}")
            if snapshot.responsibilities:
                parts.append(f"RESPONSIBILITIES:\n{truncate(snapshot.responsibilities, 700)}")
            if snapshot.skills:
                parts.append(f"SKILLS:\n{truncate(snapshot.skills, 700)}")
            context_block = "\n\n".join(parts)

        prompt = f"""{system_info}

Reply naturally to this casual message. Keep it very short (1 sentence max). Match their tone.
{f"Private context:{chr(10)}{context_block}{chr(10)}" if context_block else ""}
{f"Thread context:{chr(10)}{thread_context}{chr(10)}" if thread_context else ""}
Their message: {msg}

Your reply:"""

        try:
            response = self._llm.responses.create(
                model=config.vision_model,
                reasoning={"effort": "low"},
                input=[{"role": "user", "content": prompt}],
            )
            return (response.output_text or "").strip() or self._lightweight_fallback(category, snapshot=snapshot)
        except Exception as exc:
            log_error("context-service", "Lightweight LLM failed", exc)
            return self._lightweight_fallback(category, snapshot=snapshot)

    def _lightweight_fallback(
        self,
        category: str,
        *,
        snapshot: ContextSnapshot | None = None,
    ) -> str:
        if category == "ack":
            return "Sounds good."
        if category == "deferred":
            return "Sure, take your time."
        if category == "greeting":
            return "Hey! What's up?"
        if category == "about_me":
            summary = self._about_me_from_snapshot(snapshot)
            if summary:
                return summary
            return "I’m your work assistant, and I can help with questions about your work, tickets, and what you’ve been doing."
        return "Got it."

    def _about_me_from_snapshot(self, snapshot: ContextSnapshot | None) -> str:
        if not snapshot:
            return ""

        snippets: list[str] = []
        for block in (snapshot.role, snapshot.responsibilities, snapshot.skills):
            if not block:
                continue
            for line in block.splitlines():
                cleaned = line.strip().lstrip("-").strip()
                if not cleaned or cleaned.startswith("#") or cleaned.startswith("##") or cleaned.startswith("_"):
                    continue
                snippets.append(cleaned)
                if len(snippets) >= 2:
                    break
            if len(snippets) >= 2:
                break

        if not snippets:
            return ""
        return "I’m " + " ".join(snippets[:2])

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

    def _find_relevant_screenshot(self, text: str, intent: str | None = None) -> str | None:
        """Find nearest screenshot, optionally matching a mentioned time."""
        period = self._extract_period(text)
        target_times = self._extract_target_time_candidates(text)

        if self._is_current_query(text, intent=intent):
            match = self._time_service.get_current_activity()
            if match and match.screenshot_path:
                return match.screenshot_path

        try:
            if not target_times and not self._is_current_query(text, intent=intent):
                return self._time_service.find_nearest_screenshot(
                    query=text,
                    period=period,
                    target_time=None,
                )
            match = self._time_service.find_activity_match(
                period=period,
                target_times=target_times or None,
                query=text,
            )
            if match and match.screenshot_path:
                return match.screenshot_path
            return self._time_service.find_nearest_screenshot(
                query=text,
                period=period,
                target_time=target_times[0] if target_times else None,
            )
        except Exception as exc:
            log_error("context-service", "Screenshot lookup failed", exc)
            return None

    def _is_current_query_heuristic(self, text: str) -> bool:
        lower = text.lower()
        current_phrases = (
            "right now", "currently", "at the moment", "rn",
            "what are you doing", "what am i doing", "what i am doing",
            "what are you working", "what am i working", "what i am working",
            "what's going on", "what you doing", "what u doing",
            "doing right now", "working on now", "up to now",
        )
        return any(p in lower for p in current_phrases)

    def _is_current_query(self, text: str, intent: str | None = None) -> bool:
        """Detect if the user is asking about current/live activity."""
        if self._extract_target_time_candidates(text):
            return False
        if self._extract_period(text) != "today":
            return False
        if intent == "current_activity":
            return True
        if intent == "general_activity":
            return False
        return self._is_current_query_heuristic(text)

    def _get_current_events(self) -> str | None:
        """Fetch the most recent raw events (last 3 minutes) for live activity."""
        try:
            match = self._time_service.get_current_activity()
            if not match:
                return None
            from datetime import timezone as tz, timedelta
            pkt_tz = tz(timedelta(hours=5))
            return self._format_events_for_llm(
                match.nearby_events,
                "CURRENT ACTIVITY (what is happening right now)",
                pkt_tz,
            )
        except Exception:
            return None

    def _get_events_near_time(self, text: str) -> str | None:
        """If the user asks about a specific time, fetch raw events around that time.

        Returns a formatted string of events, or None if no time mentioned.
        """
        from datetime import timezone as tz, timedelta
        pkt_tz = tz(timedelta(hours=5))

        target_times = self._extract_target_time_candidates(text)
        if not target_times:
            return None

        try:
            match = self._time_service.find_activity_match(
                period=self._extract_period(text),
                target_times=target_times,
                query=text,
            )
            if not match:
                return None
            display_time = match.target_time.astimezone(pkt_tz).strftime("%H:%M") if match.target_time else "the requested time"
            return self._format_events_for_llm(
                match.nearby_events,
                f"EVENTS AROUND {display_time} PKT (what was actually happening)",
                pkt_tz,
            )
        except Exception:
            return None

    def _resolve_activity_context(self, text: str, *, intent: str | None = None) -> tuple[str | None, str | None]:
        """Return the exact activity context block and screenshot chosen from the same matched record."""
        try:
            if self._is_current_query(text, intent=intent):
                match = self._time_service.get_current_activity()
                if not match:
                    return None, None
                from datetime import timezone as tz, timedelta
                pkt_tz = tz(timedelta(hours=5))
                return (
                    self._format_events_for_llm(
                        match.nearby_events,
                        "CURRENT ACTIVITY (what is happening right now)",
                        pkt_tz,
                    ),
                    match.screenshot_path,
                )

            target_times = self._extract_target_time_candidates(text)
            if not target_times:
                return None, None

            match = self._time_service.find_activity_match(
                period=self._extract_period(text),
                target_times=target_times,
                query=text,
            )
            if not match:
                return None, None

            from datetime import timezone as tz, timedelta
            pkt_tz = tz(timedelta(hours=5))
            display_time = match.target_time.astimezone(pkt_tz).strftime("%H:%M") if match.target_time else "the requested time"
            return (
                self._format_events_for_llm(
                    match.nearby_events,
                    f"EVENTS AROUND {display_time} PKT (what was actually happening)",
                    pkt_tz,
                ),
                match.screenshot_path,
            )
        except Exception:
            return None, None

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

    def _extract_target_time_candidates(self, text: str) -> list[str]:
        """Extract candidate times in 24h PKT, keeping ambiguous hour inputs as both AM and PM."""
        lower = text.lower()
        m = re.search(r"(\d{1,2}):(\d{2})\s*(am|pm)", lower)
        if m:
            h, mn, ampm = int(m.group(1)), int(m.group(2)), m.group(3)
            if ampm == "pm" and h != 12:
                h += 12
            elif ampm == "am" and h == 12:
                h = 0
            return [f"{h:02d}:{mn:02d}"]

        m = re.search(r"(?<!\d)(\d{1,2})\s*(am|pm)", lower)
        if m and int(m.group(1)) <= 12:
            h, ampm = int(m.group(1)), m.group(2)
            if ampm == "pm" and h != 12:
                h += 12
            elif ampm == "am" and h == 12:
                h = 0
            return [f"{h:02d}:00"]

        m = re.search(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)", lower)
        if m:
            h, mn = int(m.group(1)), int(m.group(2))
            if h == 0 or h > 23:
                return []
            if h <= 12:
                candidates = [f"{h:02d}:{mn:02d}"]
                pm_hour = h if h == 12 else h + 12
                pm_value = f"{pm_hour:02d}:{mn:02d}"
                if pm_value not in candidates:
                    candidates.append(pm_value)
                return candidates
            return [f"{h:02d}:{mn:02d}"]

        return []

    def _extract_period(self, text: str) -> str:
        lower = text.lower()
        iso_match = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", lower)
        if iso_match:
            return iso_match.group(1)
        if "yesterday" in lower or "last night" in lower:
            return "yesterday"
        return "today"

    async def _generate_response(
        self,
        question: str,
        snapshot: ContextSnapshot,
        repo_summary: str | None,
        time_data: dict | None = None,
        *,
        activity_context: str | None = None,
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

        # Priority: exact matched activity > activity log
        has_live_events = False
        if activity_context:
            context_parts.append(activity_context)
            has_live_events = True
        else:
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
