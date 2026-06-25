"""Linear integration: turn meeting action items into Linear issues.

Tiro conversations → action items (extracted by the engine, stored in
task_queue) → Linear issues, so meeting follow-ups land in the team's tracker.

Auth: a Linear personal API key (linear.app → Settings → Security & access →
Personal API keys), stored in macOS Keychain (service=onlime,
account=linear-api-key) or LINEAR_API_KEY. A target team is required.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import structlog

from onlime.config import get_settings
from onlime.security.log_sanitize import sanitize_exc
from onlime.security.secrets import get_secret_or_env

logger = structlog.get_logger()

_API = "https://api.linear.app/graphql"


# --------------------------------------------------------------------------- #
# Pure builder (unit-testable)
# --------------------------------------------------------------------------- #

def build_issue(action: dict[str, Any], source_note: str | None = None) -> tuple[str, str]:
    """Map an action-item dict → (title, markdown description)."""
    title = (action.get("task") or action.get("title") or "할 일").strip()
    lines: list[str] = []
    if action.get("owner"):
        lines.append(f"**담당:** {action['owner']}")
    if action.get("due_date"):
        lines.append(f"**기한:** {action['due_date']}")
    src = source_note or action.get("source_note")
    if src:
        lines.append(f"**출처:** {src}")
    lines.append("\n_Onlime · Tiro 회의에서 자동 추출_")
    return title[:255], "\n".join(lines)


# --------------------------------------------------------------------------- #
# Linear GraphQL client
# --------------------------------------------------------------------------- #

class LinearClient:
    """Thin async wrapper over the Linear GraphQL API."""

    def __init__(self, api_key: str, timeout: float = 30.0) -> None:
        # Personal API keys go in Authorization as-is (no "Bearer" prefix).
        self._headers = {"Authorization": api_key, "Content-Type": "application/json"}
        self._timeout = timeout

    async def _gql(self, query: str, variables: dict | None = None) -> dict:
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(
                _API, headers=self._headers,
                json={"query": query, "variables": variables or {}},
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("errors"):
                raise RuntimeError(str(data["errors"])[:300])
            return data["data"]

    async def teams(self) -> list[dict]:
        data = await self._gql("{ teams { nodes { id name key } } }")
        return data["teams"]["nodes"]

    async def resolve_team_id(self, team_id: str = "", team_key: str = "") -> str | None:
        if team_id:
            return team_id
        teams = await self.teams()
        if team_key:
            for t in teams:
                if t["key"].lower() == team_key.lower():
                    return t["id"]
            return None
        # No team configured: auto-use the only team if there's exactly one.
        if len(teams) == 1:
            return teams[0]["id"]
        return None

    async def create_issue(
        self, team_id: str, title: str, description: str | None = None
    ) -> dict:
        query = (
            "mutation($input: IssueCreateInput!){ issueCreate(input:$input)"
            "{ success issue { id identifier url } } }"
        )
        inp: dict[str, Any] = {"teamId": team_id, "title": title[:255]}
        if description:
            inp["description"] = description
        data = await self._gql(query, {"input": inp})
        return data["issueCreate"]["issue"]

    async def team_issues(self, team_id: str) -> list[dict]:
        """List a team's active issues as {id, identifier} (paginated)."""
        out: list[dict] = []
        cursor: str | None = None
        query = (
            "query($team:ID!,$after:String){ issues(filter:{team:{id:{eq:$team}}},"
            " first:250, after:$after){ nodes{ id identifier }"
            " pageInfo{ hasNextPage endCursor } } }"
        )
        while True:
            data = await self._gql(query, {"team": team_id, "after": cursor})
            conn = data["issues"]
            out.extend(conn["nodes"])
            if not conn["pageInfo"]["hasNextPage"]:
                break
            cursor = conn["pageInfo"]["endCursor"]
        return out

    async def archive_issue(self, issue_uuid: str) -> dict:
        """Archive an issue (recoverable; frees the active-issue quota)."""
        return await self._gql(
            "mutation($id:String!){ issueArchive(id:$id){ success } }",
            {"id": issue_uuid},
        )


# --------------------------------------------------------------------------- #
# Background sync: task_queue action items → Linear issues
# --------------------------------------------------------------------------- #

class LinearSyncTask:
    """Create Linear issues for new meeting action items (task_queue)."""

    name = "linear_sync"

    def __init__(self, interval_seconds: int = 1800) -> None:
        from onlime.maintenance.base import BackgroundTask

        outer = self

        class _Task(BackgroundTask):
            name = "linear_sync"

            async def run_once(self_inner) -> None:
                outer._store = self_inner._store
                await outer._sync()

        self._bg = _Task(interval_seconds)
        self._store = None

    def _key(self) -> str | None:
        settings = get_settings()
        try:
            return get_secret_or_env(settings.linear.api_key_account, "LINEAR_API_KEY")
        except RuntimeError:
            return None

    async def _sync(self) -> None:
        settings = get_settings()
        if not settings.linear.enabled or self._store is None:
            return
        api_key = self._key()
        if not api_key:
            logger.info("linear.skipped", reason="no API key (Keychain onlime/linear-api-key)")
            return

        client = LinearClient(api_key, settings.linear.request_timeout_seconds)
        try:
            team_id = await client.resolve_team_id(
                settings.linear.team_id, settings.linear.team_key
            )
        except Exception as exc:
            logger.warning("linear.team_resolve_failed", error=sanitize_exc(exc))
            return
        if not team_id:
            logger.info("linear.skipped", reason="team not set (linear.team_id/team_key)")
            return

        # Pending action items from task_queue not yet pushed to Linear.
        cursor = await self._store.db.execute(
            "SELECT id, input_path, result FROM task_queue "
            "WHERE task_type='action_item' AND status='pending' "
            "ORDER BY created_at DESC LIMIT 100"
        )
        rows = await cursor.fetchall()
        created = 0
        for r in rows:
            row = dict(r)
            try:
                data = json.loads(row.get("result") or "{}")
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(data, dict) or data.get("linear_id") or data.get("linear_skip"):
                continue  # already synced or intentionally skipped (old backlog)
            title, desc = build_issue(data, source_note=data.get("source_note") or row.get("input_path"))
            try:
                issue = await client.create_issue(team_id, title, desc)
            except Exception as exc:
                logger.warning("linear.create_failed", error=sanitize_exc(exc))
                continue
            data["linear_id"] = issue.get("identifier")
            data["linear_url"] = issue.get("url")
            await self._store.db.execute(
                "UPDATE task_queue SET result=? WHERE id=?",
                (json.dumps(data, ensure_ascii=False), row["id"]),
            )
            created += 1
        if created:
            await self._store.db.commit()
            logger.info("linear.sync", created=created)

    async def start(self, store=None) -> None:
        await self._bg.start(store)

    async def stop(self) -> None:
        await self._bg.stop()

    def status(self) -> dict[str, Any]:
        return self._bg.status()
