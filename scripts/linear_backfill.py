#!/usr/bin/env python3
"""One-time backfill: recent meeting action items → Linear issues.

Creates Linear issues for pending task_queue action items whose meeting date
(from the source_note prefix 'YYYY-MM-DD ...') is within --days. Older items
and exact duplicates are marked linear_skip so the daemon never creates them.
Already-synced items (linear_id) are left alone. Idempotent + resumable.

Usage: python scripts/linear_backfill.py [--days 14] [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import aiosqlite  # noqa: E402

from onlime.config import get_settings  # noqa: E402
from onlime.outputs.linear import LinearClient, build_issue  # noqa: E402
from onlime.security.secrets import get_secret_or_env  # noqa: E402


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cutoff = (datetime.now() - timedelta(days=args.days)).strftime("%Y-%m-%d")
    db = str(Path(get_settings().state.db_path).expanduser())
    key = get_secret_or_env("linear-api-key", "LINEAR_API_KEY")
    client = LinearClient(key, get_settings().linear.request_timeout_seconds)
    team = await client.resolve_team_id(
        get_settings().linear.team_id, get_settings().linear.team_key
    )
    if not team:
        print("team을 정할 수 없음 (linear.team_id/team_key)")
        return 1

    conn = await aiosqlite.connect(db)
    conn.row_factory = aiosqlite.Row
    cur = await conn.execute(
        "SELECT id, result FROM task_queue WHERE task_type='action_item' "
        "AND status='pending' ORDER BY created_at"
    )
    rows = [dict(r) for r in await cur.fetchall()]

    seen: set[tuple] = set()
    created = skipped_old = skipped_dup = already = 0
    for row in rows:
        try:
            data = json.loads(row["result"] or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(data, dict) or data.get("linear_id") or data.get("linear_skip"):
            already += 1
            continue
        src = data.get("source_note", "") or ""
        m = re.match(r"(\d{4}-\d{2}-\d{2})", src)
        date = m.group(1) if m else ""
        key_ = (data.get("task", "").strip(), src)

        if not (date and date >= cutoff):
            data["linear_skip"] = "old"
        elif key_ in seen:
            data["linear_skip"] = "dup"
            skipped_dup += 1
        else:
            seen.add(key_)
            title, desc = build_issue(data, src)
            if args.dry_run:
                created += 1
                continue
            try:
                issue = await client.create_issue(team, title, desc)
                data["linear_id"] = issue.get("identifier")
                data["linear_url"] = issue.get("url")
                created += 1
                if created % 25 == 0:
                    print(f"  ... {created} issues")
                await asyncio.sleep(0.12)  # gentle on the API
            except Exception as exc:
                print(f"  ! 실패: {exc}")
                continue
        if not (date and date >= cutoff):
            skipped_old += 1
        if not args.dry_run:
            await conn.execute(
                "UPDATE task_queue SET result=? WHERE id=?",
                (json.dumps(data, ensure_ascii=False), row["id"]),
            )
    if not args.dry_run:
        await conn.commit()
    await conn.close()

    tag = "[dry-run] " if args.dry_run else ""
    print(f"{tag}생성: {created}  |  스킵(오래됨): {skipped_old}  |  스킵(중복): {skipped_dup}  |  기존: {already}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
