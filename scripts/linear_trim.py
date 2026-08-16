#!/usr/bin/env python3
"""Trim backfilled Linear issues to the N most recent meetings.

Keeps the N newest (by meeting date) Onlime-created issues active and archives
the rest (recoverable in Linear) to free the free-plan issue quota. Archived
items are re-marked linear_skip='quota_trim' in task_queue so the daemon never
recreates them.

Usage: python scripts/linear_trim.py [--keep 40] [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import aiosqlite  # noqa: E402

from onlime.config import get_settings  # noqa: E402
from onlime.outputs.linear import LinearClient  # noqa: E402
from onlime.security.secrets import get_secret_or_env  # noqa: E402


def _date(src: str) -> str:
    m = re.match(r"(\d{4}-\d{2}-\d{2})", src or "")
    return m.group(1) if m else "0000-00-00"


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", type=int, default=40)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    db = str(Path(get_settings().state.db_path).expanduser())
    key = get_secret_or_env("linear-api-key", "LINEAR_API_KEY")
    client = LinearClient(key, get_settings().linear.request_timeout_seconds)
    team = await client.resolve_team_id(
        get_settings().linear.team_id, get_settings().linear.team_key
    )

    # identifier (SEE-69) → uuid map for archiving
    id_map = {i["identifier"]: i["id"] for i in await client.team_issues(team)}

    conn = await aiosqlite.connect(db)
    conn.row_factory = aiosqlite.Row
    cur = await conn.execute(
        "SELECT id, result FROM task_queue WHERE task_type='action_item' "
        "AND status='pending' AND result LIKE '%linear_id%'"
    )
    synced = []
    for r in await cur.fetchall():
        try:
            d = json.loads(r["result"])
        except (json.JSONDecodeError, TypeError):
            continue
        if d.get("linear_id"):
            synced.append((r["id"], d))

    synced.sort(key=lambda x: _date(x[1].get("source_note", "")), reverse=True)
    keep = synced[: args.keep]
    drop = synced[args.keep:]
    print(f"동기화됨 {len(synced)}개  |  유지 {len(keep)}  |  아카이브 {len(drop)}")

    if args.dry_run:
        return 0

    archived = 0
    for row_id, d in drop:
        ident = d.get("linear_id")
        uuid = id_map.get(ident)
        if uuid:
            try:
                await client.archive_issue(uuid)
                archived += 1
                await asyncio.sleep(0.1)
            except Exception as exc:
                print(f"  ! archive 실패 {ident}: {exc}")
                continue
        # mark skip so the daemon won't recreate it
        d.pop("linear_id", None)
        d.pop("linear_url", None)
        d["linear_skip"] = "quota_trim"
        await conn.execute(
            "UPDATE task_queue SET result=? WHERE id=?",
            (json.dumps(d, ensure_ascii=False), row_id),
        )
        if archived % 25 == 0 and archived:
            print(f"  ... {archived} archived")
    await conn.commit()
    await conn.close()
    print(f"✅ 아카이브 {archived}개, 활성 유지 {len(keep)}개. quota 확보됨.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
