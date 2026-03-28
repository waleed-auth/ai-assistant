import json
import tempfile
from pathlib import Path

from openclaw_setup.shared.repo_registry import RepoRegistry


def test_resolves_exact_and_partial_repo_matches():
    with tempfile.TemporaryDirectory() as tmpdir:
        registry_path = Path(tmpdir) / "repos.json"
        registry_path.write_text(json.dumps([
            {
                "repo_id": "scale-crx",
                "display_name": "Scale CRX",
                "local_path": "/tmp/scale-crx",
                "git_remote": "origin",
                "default_branch": "main",
                "staging_branch": "staging",
                "github_repo": "waleed/scale-crx",
                "enabled": True,
                "checks": [],
            },
            {
                "repo_id": "pump-fun",
                "display_name": "Pump Fun",
                "local_path": "/tmp/pump-fun",
                "git_remote": "origin",
                "default_branch": "main",
                "staging_branch": "staging",
                "github_repo": None,
                "enabled": True,
                "checks": [],
            },
        ]))

        registry = RepoRegistry(str(registry_path))
        assert registry.resolve("scale-crx").repo is not None
        assert registry.resolve("scale-crx").repo.repo_id == "scale-crx"
        assert registry.resolve("pump").repo is not None
        assert registry.resolve("pump").repo.repo_id == "pump-fun"
        assert registry.resolve("unknown").repo is None
