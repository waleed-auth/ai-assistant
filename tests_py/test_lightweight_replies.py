"""Tests for lightweight/casual message handling.

Verifies that simple messages (greetings, acknowledgments, about-me questions)
skip the heavy context pipeline and respond quickly.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openclaw_setup.services.workflow.context_service import ContextService


class TestClassifyLightweight:
    """Test that _classify_lightweight correctly detects casual messages."""

    def _svc(self) -> ContextService:
        with tempfile.TemporaryDirectory() as d:
            return ContextService(context_dir=d)

    def test_ack_ok(self):
        svc = self._svc()
        assert svc._classify_lightweight("ok") == "ack"

    def test_ack_thanks(self):
        svc = self._svc()
        assert svc._classify_lightweight("thanks") == "ack"

    def test_ack_sounds_good(self):
        svc = self._svc()
        assert svc._classify_lightweight("sounds good") == "ack"

    def test_ack_gotcha(self):
        svc = self._svc()
        assert svc._classify_lightweight("gotcha") == "ack"

    def test_ack_cool(self):
        svc = self._svc()
        assert svc._classify_lightweight("cool") == "ack"

    def test_ack_with_punctuation(self):
        svc = self._svc()
        assert svc._classify_lightweight("ok!") == "ack"
        assert svc._classify_lightweight("thanks!") == "ack"
        assert svc._classify_lightweight("gotcha.") == "ack"

    def test_deferred_will_let_you_know(self):
        svc = self._svc()
        assert svc._classify_lightweight("I'll let you know") == "deferred"

    def test_deferred_let_me_check(self):
        svc = self._svc()
        assert svc._classify_lightweight("let me check") == "deferred"

    def test_deferred_brb(self):
        svc = self._svc()
        assert svc._classify_lightweight("brb") == "deferred"

    def test_greeting_hey(self):
        svc = self._svc()
        assert svc._classify_lightweight("hey") == "greeting"

    def test_greeting_good_morning(self):
        svc = self._svc()
        assert svc._classify_lightweight("good morning") == "greeting"

    def test_greeting_hi_there(self):
        svc = self._svc()
        assert svc._classify_lightweight("hi there") == "greeting"

    def test_greeting_with_long_followup_is_not_casual(self):
        """'hey what are you working on right now?' should NOT be a casual greeting."""
        svc = self._svc()
        assert svc._classify_lightweight("hey what are you working on right now?") is None

    def test_about_me_who_are_you(self):
        svc = self._svc()
        assert svc._classify_lightweight("who are you?") == "about_me"

    def test_about_me_what_can_you_do(self):
        svc = self._svc()
        assert svc._classify_lightweight("what can you do?") == "about_me"

    def test_about_me_capabilities(self):
        svc = self._svc()
        assert svc._classify_lightweight("tell me about your capabilities") == "about_me"

    def test_about_me_are_you_a_bot(self):
        svc = self._svc()
        assert svc._classify_lightweight("are you a bot?") == "about_me"

    def test_activity_question_is_not_casual(self):
        """Work/activity questions need full context."""
        svc = self._svc()
        assert svc._classify_lightweight("what am I working on?") is None

    def test_time_question_is_not_casual(self):
        svc = self._svc()
        assert svc._classify_lightweight("how much time did I spend on scale-crx?") is None

    def test_task_request_is_not_casual(self):
        svc = self._svc()
        assert svc._classify_lightweight("fix the login bug in scale-crx") is None

    def test_thread_context_stripped_for_classification(self):
        """Thread prefix should be stripped so 'ok' in latest message is still detected."""
        svc = self._svc()
        text = "Previous messages in thread:\nsome earlier message\n\nLatest message: ok"
        assert svc._classify_lightweight(text) == "ack"

    def test_salam_greeting(self):
        svc = self._svc()
        assert svc._classify_lightweight("assalamu alaikum") == "greeting"

    def test_lol_is_ack(self):
        svc = self._svc()
        assert svc._classify_lightweight("lol") == "ack"


class TestLightweightFallback:
    """Test fallback responses when LLM is unavailable."""

    def _svc(self) -> ContextService:
        with tempfile.TemporaryDirectory() as d:
            return ContextService(context_dir=d)

    def test_ack_fallback(self):
        svc = self._svc()
        assert "good" in svc._lightweight_fallback("ack").lower()

    def test_deferred_fallback(self):
        svc = self._svc()
        assert "time" in svc._lightweight_fallback("deferred").lower()

    def test_greeting_fallback(self):
        svc = self._svc()
        assert "hey" in svc._lightweight_fallback("greeting").lower()

    def test_about_me_fallback(self):
        svc = self._svc()
        resp = svc._lightweight_fallback("about_me")
        assert "assistant" in resp.lower()
        assert "ticket" in resp.lower() or "linear" in resp.lower()


class TestAnswerQueryLightweightPath:
    """Test that answer_query skips full context for casual messages."""

    @pytest.mark.asyncio
    async def test_casual_message_skips_context_loading(self):
        """'ok' should NOT trigger load_snapshot_via_mcp or time_service."""
        with tempfile.TemporaryDirectory() as d:
            svc = ContextService(context_dir=d)
            svc._llm = None  # force fallback

            with patch.object(svc, "load_snapshot_via_mcp") as mock_mcp, \
                 patch.object(svc, "_get_time_summary") as mock_time:

                result = await svc.answer_query("ok")

                mock_mcp.assert_not_called()
                mock_time.assert_not_called()
                assert result["answer"] == "Sounds good."
                assert result["screenshot"] is None

    @pytest.mark.asyncio
    async def test_about_me_skips_context_loading(self):
        with tempfile.TemporaryDirectory() as d:
            svc = ContextService(context_dir=d)
            svc._llm = None

            with patch.object(svc, "load_snapshot_via_mcp") as mock_mcp:
                result = await svc.answer_query("who are you?")
                mock_mcp.assert_not_called()
                assert "assistant" in result["answer"].lower()

    @pytest.mark.asyncio
    async def test_activity_question_still_loads_context(self):
        """Real questions should still go through the full pipeline."""
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "ACTIVITY_LOG.md").write_text("# Activity\nWorking on auth")
            svc = ContextService(context_dir=d)
            svc._llm = None

            # Verify _classify_lightweight returns None for activity questions
            assert svc._classify_lightweight("what are you working on?") is None

            with patch.object(svc, "load_snapshot_via_mcp", new_callable=AsyncMock) as mock_mcp, \
                 patch.object(svc, "_get_time_summary", return_value=None):
                from openclaw_setup.services.workflow.context_service import ContextSnapshot
                mock_mcp.return_value = ContextSnapshot(activity_log="Working on auth")

                result = await svc.answer_query("what are you working on?")
                mock_mcp.assert_called_once()
                assert len(result["answer"]) > 0

    @pytest.mark.asyncio
    async def test_greeting_with_llm_gets_natural_response(self):
        """When LLM is available, greeting gets a natural short reply."""
        with tempfile.TemporaryDirectory() as d:
            svc = ContextService(context_dir=d)
            mock_llm = MagicMock()
            mock_response = MagicMock()
            mock_response.output_text = "Hey! What's going on?"
            mock_llm.responses.create.return_value = mock_response
            svc._llm = mock_llm

            result = await svc.answer_query("hey")

            assert result["answer"] == "Hey! What's going on?"
            # Should have called LLM but with lightweight prompt (no context loading)
            mock_llm.responses.create.assert_called_once()
            call_prompt = mock_llm.responses.create.call_args[1]["input"][0]["content"]
            # Should NOT contain RECENT ACTIVITY or TIME TRACKING
            assert "RECENT ACTIVITY" not in call_prompt
            assert "TIME TRACKING" not in call_prompt
