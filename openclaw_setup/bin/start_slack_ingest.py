import asyncio

from ..services.slack.ingest import start_slack_ingest


def main() -> None:
    asyncio.run(start_slack_ingest())


if __name__ == "__main__":
    main()
