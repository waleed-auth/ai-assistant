from types import SimpleNamespace

import pytest
from slack_sdk.errors import SlackApiError

from openclaw_setup.services.slack.client import SlackNotifier


class _FakeSlackClient:
    def __init__(self, upload_exc: Exception | None = None) -> None:
        self.upload_exc = upload_exc
        self.messages: list[str] = []
        self.upload_kwargs = None

    async def chat_postMessage(self, *, channel: str, thread_ts: str | None = None, text: str, blocks=None):
        self.messages.append(text)
        return {"ts": "123.456"}

    async def files_upload_v2(self, **kwargs):
        self.upload_kwargs = kwargs
        if self.upload_exc:
            raise self.upload_exc
        return {"ok": True}


@pytest.mark.asyncio
async def test_post_thread_with_screenshot_reports_missing_scope(tmp_path):
    screenshot = tmp_path / "screen.png"
    screenshot.write_bytes(b"png")
    notifier = SlackNotifier()
    response = {"ok": False, "error": "missing_scope", "needed": "files:write:user"}
    exc = SlackApiError(message="missing scope", response=SimpleNamespace(get=response.get))
    fake = _FakeSlackClient(upload_exc=exc)
    notifier._client = fake
    notifier._upload_client = fake

    await notifier.post_thread_with_screenshot("C123", "111.222", "Here you go", str(screenshot))

    assert fake.messages == [
        "Here you go",
        "I found the screenshot, but Slack blocked the upload (`missing_scope`). Missing scope: `files:write:user`.",
    ]


@pytest.mark.asyncio
async def test_post_thread_with_screenshot_uses_image_upload_payload(tmp_path):
    screenshot = tmp_path / "screen.png"
    screenshot.write_bytes(b"png")
    notifier = SlackNotifier()
    fake = _FakeSlackClient()
    notifier._client = fake
    notifier._upload_client = fake

    await notifier.post_thread_with_screenshot("C123", "111.222", "Here you go", str(screenshot))

    assert fake.upload_kwargs is not None
    assert fake.upload_kwargs["channel"] == "C123"
    assert fake.upload_kwargs["thread_ts"] == "111.222"
    upload = fake.upload_kwargs["file_uploads"][0]
    assert upload["file"] == str(screenshot)
    assert upload["filename"] == "screen.png"
    assert upload["title"] == "screen"
