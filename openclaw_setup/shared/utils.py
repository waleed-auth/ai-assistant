from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import TypeVar

T = TypeVar("T")


def ensure_dir(path: str) -> None:
    Path(path).mkdir(parents=True, exist_ok=True)


def write_text_file(path: str, content: str) -> None:
    ensure_dir(str(Path(path).parent))
    Path(path).write_text(content, encoding="utf-8")


def read_json_file(path: str, fallback: T) -> T:
    if not Path(path).exists():
        return fallback
    return json.loads(Path(path).read_text(encoding="utf-8"))


def sha1(input_str: str) -> str:
    return hashlib.sha1(input_str.encode()).hexdigest()


def make_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4()}"


def slugify(input_str: str, max_length: int = 48) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "-", input_str.lower())
    normalized = re.sub(r"^-+|-+$", "", normalized)[:max_length]
    return normalized or "task"


def resolve_from_cwd(value: str) -> str:
    if value.startswith("/"):
        return value
    return os.path.join(os.getcwd(), value)


def truncate(text: str, max_len: int = 300) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."


def format_iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def safe_json_parse(value: str, fallback: T) -> T:
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return fallback


def redact_secrets(text: str) -> str:
    text = re.sub(r"\b(xoxb|xapp|xoxp)-[A-Za-z0-9-]+\b", "[redacted-slack-token]", text)
    text = re.sub(r"\b(sk-[A-Za-z0-9]+)\b", "[redacted-openai-key]", text)
    text = re.sub(r"\b(gh[pousr]_[A-Za-z0-9_]+)\b", "[redacted-github-token]", text)
    return text
