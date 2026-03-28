from openclaw_setup.services.workflow.orchestrator import WorkflowOrchestrator
from openclaw_setup.shared.types import Capability


def test_detects_create_pr_followup():
    orchestrator = WorkflowOrchestrator()
    assert orchestrator._is_pr_followup_request("create pr", [Capability.REPO_READ, Capability.GITHUB_PR]) is True


def test_does_not_treat_edit_task_as_pr_followup():
    orchestrator = WorkflowOrchestrator()
    assert (
        orchestrator._is_pr_followup_request(
            "create pr and fix readme",
            [Capability.REPO_READ, Capability.REPO_EDIT, Capability.GITHUB_PR],
        )
        is False
    )
