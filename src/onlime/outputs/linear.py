"""Linear integration: turn meeting action items into Linear issues.

Tiro conversations → action items (extracted by the engine, stored in
task_queue) → Linear issues, so meeting follow-ups land in the team's tracker.

Auth: a Linear personal API key (linear.app → Settings → Security & access →
Personal API keys), stored in macOS Keychain (service=onlime,
account=linear-api-key) or LINEAR_API_KEY. A target team is required.
"""

from __future__ import annotations

import json
import re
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

_JUDGE_PROMPT = """다음은 최동인의 통화/회의에서 자동 추출된 액션아이템 후보다.
이 중 'Linear로 추적할 가치가 있는, 최동인 본인의 실제 할 일/약속'만 골라라.

반드시 제외:
- 통화 중 실시간 로지스틱스 (이동/대기/합류/위치 공유/도착/문 열기/내려가기 등)
- 다른 사람의 발언·계획 (최동인의 일이 아닌 것)
- 너무 사소하거나 일회성인 잡담

통과 항목은 프로젝트로 분류:
- AIP (AI당/정치/창당/연구/한성/넥스트노벨)
- THEHACK (더해커톤/해커톤/커밋)
- 참치 (참치상사/AX/콜센터/조용민)
- 보로메오 (법률/AI Lawfirm)
- 기타

후보:
{items}

JSON 배열만 출력(통과한 것만, 설명 없이):
[{{"idx": 번호, "project": "분류", "title": "다듬은 한 줄 제목"}}]
하나도 없으면 []"""


async def judge_action_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """LLM quality gate: keep only real trackable tasks, classified by project.

    Filters out call logistics / other people's statements / trivia, so only
    meaningful commitments by 최동인 become Linear issues.
    """
    import json as _json

    from onlime.llm import call_llm

    if not items:
        return []

    out: list[dict[str, Any]] = []
    # Judge in batches so each response stays small + complete (avoids the
    # token-limit truncation that breaks JSON parsing on large inputs).
    batch = 35
    for start in range(0, len(items), batch):
        chunk = items[start:start + batch]
        listed = "\n".join(
            f"{i}. [{(it.get('source_note') or '')[:28]}] {it.get('task', '')}"
            for i, it in enumerate(chunk)
        )
        try:
            raw = await call_llm(
                _JUDGE_PROMPT.format(items=listed), max_tokens=2000, caller="linear_judge"
            )
            m = re.search(r"\[.*\]", raw, re.S)  # strips ```json fences / prose
            kept = _json.loads(m.group(0)) if m else []
        except Exception as exc:
            logger.warning("linear.judge_failed", error=sanitize_exc(exc))
            continue
        for k in kept:
            if not isinstance(k, dict):
                continue
            idx = k.get("idx")
            if not isinstance(idx, int) or not (0 <= idx < len(chunk)):
                continue
            src = chunk[idx]
            out.append({
                **src,
                "project": k.get("project") or "기타",
                "refined_title": (k.get("title") or src.get("task") or "").strip(),
            })
    return out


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

    _LABEL_COLORS = {
        "AIP": "#8b5cf6", "THEHACK": "#f59e0b", "참치": "#06b6d4",
        "보로메오": "#ef4444", "기타": "#6b7280",
    }

    async def ensure_label(self, team_id: str, name: str) -> str | None:
        """Get or create a team label by name; returns its id."""
        data = await self._gql(
            "query($t:ID!){ issueLabels(filter:{team:{id:{eq:$t}}}, first:250)"
            "{ nodes{ id name } } }", {"t": team_id})
        for n in data["issueLabels"]["nodes"]:
            if n["name"].lower() == name.lower():
                return n["id"]
        try:
            d = await self._gql(
                "mutation($i:IssueLabelCreateInput!){ issueLabelCreate(input:$i)"
                "{ issueLabel{ id } } }",
                {"i": {"name": name, "teamId": team_id,
                       "color": self._LABEL_COLORS.get(name, "#6b7280")}})
            return d["issueLabelCreate"]["issueLabel"]["id"]
        except Exception:
            return None

    async def create_issue_full(
        self, team_id: str, title: str, description: str, label_id: str | None = None
    ) -> dict:
        inp: dict[str, Any] = {"teamId": team_id, "title": title[:255], "description": description}
        if label_id:
            inp["labelIds"] = [label_id]
        data = await self._gql(
            "mutation($input: IssueCreateInput!){ issueCreate(input:$input)"
            "{ issue { id identifier url } } }", {"input": inp})
        return data["issueCreate"]["issue"]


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

        # Pending action items not yet pushed to / skipped for Linear.
        cursor = await self._store.db.execute(
            "SELECT id, input_path, result FROM task_queue "
            "WHERE task_type='action_item' AND status='pending' "
            "ORDER BY created_at DESC LIMIT 60"
        )
        pending: list[dict[str, Any]] = []
        for r in await cursor.fetchall():
            row = dict(r)
            try:
                data = json.loads(row.get("result") or "{}")
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(data, dict) or data.get("linear_id") or data.get("linear_skip"):
                continue
            data["_row_id"] = row["id"]
            pending.append(data)
        if not pending:
            return

        # Quality gate: only real, trackable tasks become issues. Everything
        # else is marked skip so it is never re-judged or created.
        kept = await judge_action_items(pending)
        kept_by_row = {k["_row_id"]: k for k in kept if "_row_id" in k}

        created = 0
        label_cache: dict[str, str | None] = {}
        for data in pending:
            row_id = data["_row_id"]
            picked = kept_by_row.get(row_id)
            if picked is None:
                data["linear_skip"] = "not_actionable"
            else:
                project = picked.get("project", "기타")
                if project not in label_cache:
                    label_cache[project] = await client.ensure_label(team_id, project)
                title, desc = build_issue(
                    {**data, "task": picked.get("refined_title") or data.get("task")},
                    source_note=data.get("source_note"),
                )
                desc = f"**프로젝트:** {project}\n\n" + desc
                try:
                    issue = await client.create_issue_full(
                        team_id, title, desc, label_cache[project]
                    )
                except Exception as exc:
                    logger.warning("linear.create_failed", error=sanitize_exc(exc))
                    continue
                data["linear_id"] = issue.get("identifier")
                data["linear_url"] = issue.get("url")
                created += 1
            data.pop("_row_id", None)
            await self._store.db.execute(
                "UPDATE task_queue SET result=? WHERE id=?",
                (json.dumps(data, ensure_ascii=False), row_id),
            )
        await self._store.db.commit()
        if created:
            logger.info("linear.sync", created=created, judged=len(pending))

    async def start(self, store=None) -> None:
        await self._bg.start(store)

    async def stop(self) -> None:
        await self._bg.stop()

    def status(self) -> dict[str, Any]:
        return self._bg.status()
