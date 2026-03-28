import asyncio

from ..services.observation.indexer import ObservationIndexer
from ..services.observation.vision import VisionFallback


def main() -> None:
    indexer = ObservationIndexer(VisionFallback())
    asyncio.run(indexer.watch())


if __name__ == "__main__":
    main()
