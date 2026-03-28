from __future__ import annotations

from dataclasses import dataclass

import httpx

from ...shared.config import config


@dataclass
class LinearIssue:
    identifier: str
    title: str
    description: str | None
    state_name: str | None
    state_type: str | None
    assignee_name: str | None
    assignee_email: str | None
    project_name: str | None
    priority: int | None
    team_key: str | None
    team_name: str | None
    url: str | None
    id: str | None = None  # Linear internal UUID, needed for create_comment


@dataclass
class LinearUser:
    id: str
    name: str | None
    email: str | None


class LinearClient:
    def __init__(self) -> None:
        self._api_key = config.linear_api_key
        self._api_url = config.linear_api_url

    @property
    def enabled(self) -> bool:
        return bool(self._api_key)

    async def get_viewer(self) -> LinearUser:
        if not self._api_key:
            raise RuntimeError("LINEAR_API_KEY is not configured.")

        query = """
        query Viewer {
          viewer {
            id
            name
            email
          }
        }
        """
        payload = await self._post(query, {})
        viewer = payload.get("viewer")
        if not viewer:
            raise RuntimeError("Linear viewer was not returned.")
        return LinearUser(
            id=viewer["id"],
            name=viewer.get("name"),
            email=viewer.get("email"),
        )

    async def get_issue(self, issue_id: str) -> LinearIssue:
        if not self._api_key:
            raise RuntimeError("LINEAR_API_KEY is not configured.")

        query = """
        query IssueById($id: String!) {
          issue(id: $id) {
            id
            identifier
            title
            description
            priority
            url
            state {
              name
              type
            }
            assignee {
              name
              email
            }
            project {
              name
            }
            team {
              key
              name
            }
          }
        }
        """
        payload = await self._post(query, {"id": issue_id})
        issue = payload.get("issue")
        if not issue:
            raise RuntimeError(f"Linear issue {issue_id} was not found.")

        team = issue.get("team") or {}
        state = issue.get("state") or {}
        assignee = issue.get("assignee") or {}
        project = issue.get("project") or {}
        return LinearIssue(
            identifier=issue["identifier"],
            title=issue["title"],
            description=issue.get("description"),
            state_name=state.get("name"),
            state_type=state.get("type"),
            assignee_name=assignee.get("name"),
            assignee_email=assignee.get("email"),
            project_name=project.get("name"),
            priority=issue.get("priority"),
            team_key=team.get("key"),
            team_name=team.get("name"),
            id=issue.get("id"),
            url=issue.get("url"),
        )

    async def list_assigned_issues(
        self,
        *,
        email: str | None = None,
        include_completed: bool = False,
        limit: int = 10,
    ) -> list[LinearIssue]:
        if not self._api_key:
            raise RuntimeError("LINEAR_API_KEY is not configured.")

        target_email = email
        if not target_email:
            target_email = (await self.get_viewer()).email
        if not target_email:
            raise RuntimeError("Could not determine Linear user email.")

        state_filter = ""
        if not include_completed:
            state_filter = ', state: { type: { nin: ["completed", "canceled"] } }'

        query = f"""
        query AssignedIssues($email: String!, $limit: Int!) {{
          issues(
            filter: {{ assignee: {{ email: {{ eq: $email }} }}{state_filter} }}
            first: $limit
          ) {{
            nodes {{
              identifier
              title
              description
              priority
              url
              state {{
                name
                type
              }}
              assignee {{
                name
                email
              }}
              project {{
                name
              }}
              team {{
                key
                name
              }}
            }}
          }}
        }}
        """
        payload = await self._post(query, {"email": target_email, "limit": limit})
        nodes = (payload.get("issues") or {}).get("nodes") or []
        issues: list[LinearIssue] = []
        for issue in nodes:
            team = issue.get("team") or {}
            state = issue.get("state") or {}
            assignee = issue.get("assignee") or {}
            project = issue.get("project") or {}
            issues.append(
                LinearIssue(
                    identifier=issue["identifier"],
                    title=issue["title"],
                    description=issue.get("description"),
                    state_name=state.get("name"),
                    state_type=state.get("type"),
                    assignee_name=assignee.get("name"),
                    assignee_email=assignee.get("email"),
                    project_name=project.get("name"),
                    priority=issue.get("priority"),
                    team_key=team.get("key"),
                    team_name=team.get("name"),
                    url=issue.get("url"),
                )
            )
        return issues

    async def search_issues(self, query: str, team_id: str | None = None, limit: int = 5) -> list[LinearIssue]:
        """Search for existing issues matching a query string."""
        if not self._api_key:
            raise RuntimeError("LINEAR_API_KEY is not configured.")

        target_team_id = team_id or config.linear_team_id
        team_filter = f', team: {{ id: {{ eq: "{target_team_id}" }} }}' if target_team_id else ""

        gql = f"""
        query SearchIssues($query: String!, $limit: Int!) {{
          issueSearch(query: $query, first: $limit, filter: {{
            state: {{ type: {{ nin: ["completed", "canceled"] }} }}
            {team_filter}
          }}) {{
            nodes {{
              id
              identifier
              title
              description
              url
              state {{ name type }}
              assignee {{ name email }}
              project {{ name }}
              team {{ key name }}
              priority
            }}
          }}
        }}
        """
        payload = await self._post(gql, {"query": query, "limit": limit})
        nodes = (payload.get("issueSearch") or {}).get("nodes") or []
        results: list[LinearIssue] = []
        for issue in nodes:
            team = issue.get("team") or {}
            state = issue.get("state") or {}
            assignee = issue.get("assignee") or {}
            project = issue.get("project") or {}
            results.append(LinearIssue(
                identifier=issue["identifier"],
                title=issue["title"],
                description=issue.get("description"),
                state_name=state.get("name"),
                state_type=state.get("type"),
                assignee_name=assignee.get("name"),
                assignee_email=assignee.get("email"),
                project_name=project.get("name"),
                priority=issue.get("priority"),
                team_key=team.get("key"),
                team_name=team.get("name"),
                url=issue.get("url"),
                id=issue.get("id"),
            ))
        return results

    async def create_issue(
        self, title: str, description: str | None = None, team_id: str | None = None,
    ) -> LinearIssue:
        """Create a new Linear issue. Returns the created issue."""
        if not self._api_key:
            raise RuntimeError("LINEAR_API_KEY is not configured.")

        target_team_id = team_id or config.linear_team_id
        if not target_team_id:
            raise RuntimeError("LINEAR_TEAM_ID is not configured. Set it in .env to create tickets.")

        mutation = """
        mutation CreateIssue($title: String!, $description: String, $teamId: String!) {
          issueCreate(input: { title: $title, description: $description, teamId: $teamId }) {
            success
            issue {
              id
              identifier
              title
              description
              url
              state {
                name
                type
              }
              team {
                key
                name
              }
            }
          }
        }
        """
        payload = await self._post(mutation, {
            "title": title,
            "description": description,
            "teamId": target_team_id,
        })
        result = payload.get("issueCreate") or {}
        if not result.get("success"):
            raise RuntimeError("Failed to create Linear issue.")

        issue = result["issue"]
        team = issue.get("team") or {}
        state = issue.get("state") or {}
        return LinearIssue(
            identifier=issue["identifier"],
            title=issue["title"],
            description=issue.get("description"),
            state_name=state.get("name"),
            state_type=state.get("type"),
            assignee_name=None,
            assignee_email=None,
            project_name=None,
            priority=None,
            team_key=team.get("key"),
            team_name=team.get("name"),
            url=issue.get("url"),
            id=issue.get("id"),
        )

    async def create_comment(self, issue_id: str, body: str) -> None:
        if not self._api_key:
            raise RuntimeError("LINEAR_API_KEY is not configured.")

        mutation = """
        mutation CreateComment($issueId: String!, $body: String!) {
          commentCreate(input: { issueId: $issueId, body: $body }) {
            success
          }
        }
        """
        payload = await self._post(mutation, {"issueId": issue_id, "body": body})
        result = payload.get("commentCreate") or {}
        if not result.get("success"):
            raise RuntimeError(f"Failed to create Linear comment for {issue_id}.")

    async def _post(self, query: str, variables: dict) -> dict:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.post(
                self._api_url,
                headers={
                    "Authorization": self._api_key or "",
                    "Content-Type": "application/json",
                },
                json={"query": query, "variables": variables},
            )
            response.raise_for_status()
            payload = response.json()

        if payload.get("errors"):
            message = payload["errors"][0].get("message", "Unknown Linear API error")
            raise RuntimeError(message)

        return payload.get("data") or {}
