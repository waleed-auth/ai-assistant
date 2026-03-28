from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .config import config
from .types import RepoRegistryEntry


@dataclass
class ResolveResult:
    repo: RepoRegistryEntry | None = None
    reason: str | None = None
    candidates: list[str] = field(default_factory=list)


class RepoRegistry:
    def __init__(self, registry_path: str | None = None) -> None:
        self._registry_path = registry_path or config.repo_registry_path
        self._entries: list[RepoRegistryEntry] = []
        self.reload()

    def reload(self) -> None:
        raw = json.loads(Path(self._registry_path).read_text(encoding="utf-8"))
        self._entries = [
            RepoRegistryEntry.model_validate(entry)
            for entry in raw
            if entry.get("enabled", True)
        ]

    def list_allowed(self) -> list[RepoRegistryEntry]:
        return list(self._entries)

    def resolve(self, input_str: str | None = None) -> ResolveResult:
        if not input_str or not input_str.strip():
            if len(self._entries) == 1:
                return ResolveResult(repo=self._entries[0])
            return ResolveResult(
                reason="No repo specified.",
                candidates=[e.repo_id for e in self._entries],
            )

        needle = input_str.lower().strip()
        exact = next(
            (e for e in self._entries if e.repo_id.lower() == needle or e.display_name.lower() == needle),
            None,
        )
        if exact:
            return ResolveResult(repo=exact)

        partial = [
            e
            for e in self._entries
            if needle in e.repo_id.lower() or needle in e.display_name.lower()
        ]
        if len(partial) == 1:
            return ResolveResult(repo=partial[0])
        if len(partial) > 1:
            return ResolveResult(
                reason="Multiple repo matches found.",
                candidates=[e.repo_id for e in partial],
            )

        return ResolveResult(
            reason="Repo is not registered locally.",
            candidates=[e.repo_id for e in self._entries],
        )
