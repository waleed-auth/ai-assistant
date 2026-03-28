from openclaw_setup.services.repo.git import _normalize_shell_command, resolve_verification_commands


def test_uses_only_configured_verification_commands():
    commands = resolve_verification_commands("/tmp/does-not-matter", ["npm run lint", "npm run build"])
    assert commands == ["npm run lint", "npm run build"]


def test_normalize_shell_command_uses_resolved_npm_path():
    normalized = _normalize_shell_command("npm run lint")
    assert normalized.endswith(" run lint")
    assert "npm" in normalized
