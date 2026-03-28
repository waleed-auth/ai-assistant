import asyncio

from ..services.observation.activitywatch import poll_loop


def main() -> None:
    asyncio.run(poll_loop())


if __name__ == "__main__":
    main()
