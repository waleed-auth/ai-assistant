import asyncio

from ..services.workflow.orchestrator import start_workflow_orchestrator


def main() -> None:
    asyncio.run(start_workflow_orchestrator())


if __name__ == "__main__":
    main()
