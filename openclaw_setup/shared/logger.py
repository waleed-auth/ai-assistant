from __future__ import annotations

import logging
import sys
from typing import Any

_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(logging.Formatter("[%(asctime)s] [%(name)s] %(message)s"))


def _get_logger(service: str) -> logging.Logger:
    logger = logging.getLogger(service)
    if not logger.handlers:
        logger.addHandler(_handler)
        logger.setLevel(logging.INFO)
    return logger


def log(service: str, message: str, meta: dict[str, Any] | None = None) -> None:
    logger = _get_logger(service)
    if meta:
        logger.info("%s %s", message, meta)
    else:
        logger.info(message)


def log_error(service: str, message: str, error: Any) -> None:
    logger = _get_logger(service)
    logger.error("%s %s", message, error)
