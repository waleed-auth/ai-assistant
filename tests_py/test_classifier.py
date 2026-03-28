from openclaw_setup.services.workflow.classifier import classify_request, infer_capabilities
from openclaw_setup.shared.types import Capability, RepoRegistryEntry

REPOS = [
    RepoRegistryEntry(
        repo_id="scale-crx",
        display_name="Scale CRX",
        local_path="/tmp/scale-crx",
        git_remote="origin",
        default_branch="main",
        staging_branch="staging",
        github_repo="waleed/scale-crx",
        enabled=True,
        checks=["pnpm test"],
    )
]


def test_classifies_informational_questions_as_queries():
    result = classify_request("What am I focused on today in scale-crx?", REPOS)
    assert result.kind.value == "query"
    assert result.repo_query == "scale-crx"


def test_classifies_implementation_requests_as_tasks():
    result = classify_request("Fix the onboarding modal in scale-crx and create a PR", REPOS)
    assert result.kind.value == "task"
    assert Capability.REPO_EDIT in result.capabilities
    assert Capability.GITHUB_PR in result.capabilities
    assert result.risk_level.value == "high"


def test_derives_capabilities_from_task_verbs():
    caps = infer_capabilities("Run tests, commit the change, and push it")
    assert Capability.REPO_READ in caps
    assert Capability.REPO_TEST in caps
    assert Capability.REPO_COMMIT in caps
    assert Capability.REPO_PUSH in caps


def test_ticket_detail_question_stays_a_query():
    result = classify_request("Tell me about SCL-166 in detail", REPOS)
    assert result.kind.value == "query"
    assert result.capabilities == [Capability.REPO_READ]


def test_solve_ticket_counts_as_task():
    result = classify_request("Solve SCL-166", REPOS)
    assert result.kind.value == "task"
    assert Capability.REPO_EDIT in result.capabilities


def test_create_new_api_gets_full_task_capabilities():
    result = classify_request(
        "I want to create new api in platform-aph to report automated posts per thread",
        REPOS,
    )
    assert result.kind.value == "task"
    assert Capability.REPO_EDIT in result.capabilities
    assert Capability.REPO_BRANCH in result.capabilities
    assert Capability.REPO_COMMIT in result.capabilities
    assert Capability.REPO_PUSH in result.capabilities
    assert Capability.GITHUB_PR in result.capabilities
