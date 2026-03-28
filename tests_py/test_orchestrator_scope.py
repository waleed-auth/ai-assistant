from openclaw_setup.services.workflow.orchestrator import WorkflowOrchestrator


def test_readme_only_scope_rejects_unrelated_files():
    orchestrator = WorkflowOrchestrator()
    error = orchestrator._validate_task_scope(
        "Improve the README for platform-cgg",
        [
            "README.md",
            ".gitignore",
            "README.md.bak.1774336835",
            "ai-assistant-openclaw/docs/screenshots/.gitkeep",
        ],
    )
    assert error is not None
    assert ".gitignore" in error


def test_readme_only_scope_allows_markdown_docs():
    orchestrator = WorkflowOrchestrator()
    error = orchestrator._validate_task_scope(
        "Improve the README for platform-cgg",
        [
            "README.md",
            "docs/setup.md",
        ],
    )
    assert error is None


def test_readme_only_scope_allows_readme_after_backup_cleanup():
    orchestrator = WorkflowOrchestrator()
    error = orchestrator._validate_task_scope(
        "Improve the README for platform-cgg",
        [
            "README.md",
        ],
    )
    assert error is None
