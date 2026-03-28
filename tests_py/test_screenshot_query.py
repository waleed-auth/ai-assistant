from unittest.mock import patch

from openclaw_setup.services.workflow.context_service import ContextService


def test_direct_screenshot_request_returns_candidate():
    service = ContextService()
    with patch.object(service._time_service, "find_nearest_screenshot", return_value="/tmp/shot.png"):
        result = service._find_relevant_screenshot("show me the screenshot")
    assert result == "/tmp/shot.png"
