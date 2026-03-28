import asyncio
import tempfile
from pathlib import Path

from openclaw_setup.services.repo.git import cleanup_transient_files


def test_cleanup_transient_files_removes_backup_and_screenshot_artifacts():
    with tempfile.TemporaryDirectory() as tmpdir:
        repo = Path(tmpdir)
        (repo / "README.md.bak").write_text("backup", encoding="utf-8")
        screenshots = repo / "ai-assistant-openclaw" / "docs" / "screenshots"
        screenshots.mkdir(parents=True)
        (screenshots / ".gitkeep").write_text("", encoding="utf-8")

        removed = asyncio.run(
            cleanup_transient_files(
                tmpdir,
                [
                    "README.md.bak",
                    "ai-assistant-openclaw/docs/screenshots/.gitkeep",
                ],
            )
        )

        assert "README.md.bak" in removed
        assert "ai-assistant-openclaw/docs/screenshots/.gitkeep" in removed
        assert not (repo / "README.md.bak").exists()
        assert not screenshots.exists()
