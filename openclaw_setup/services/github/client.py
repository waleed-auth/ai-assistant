from __future__ import annotations

from dataclasses import dataclass

from github import Github

from ...shared.config import config


@dataclass
class PullRequestResult:
    url: str
    number: int


class GithubClient:
    def __init__(self) -> None:
        self._gh: Github | None = None
        if config.github_token:
            self._gh = Github(login_or_token=config.github_token, base_url=config.github_api_base_url)

    async def create_pull_request(
        self, *, github_repo: str, title: str, body: str, head: str, base: str
    ) -> PullRequestResult:
        if not self._gh:
            raise RuntimeError("GITHUB_TOKEN is not configured.")

        parts = github_repo.split("/")
        if len(parts) != 2:
            raise RuntimeError(f"Invalid github_repo value: {github_repo}")

        repo = self._gh.get_repo(github_repo)
        pr = repo.create_pull(title=title, body=body, head=head, base=base)
        return PullRequestResult(url=pr.html_url, number=pr.number)
