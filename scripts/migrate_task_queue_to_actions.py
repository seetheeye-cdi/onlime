"""One-shot migration: task_queue action_item rows → action_lifecycle table.

The legacy extractor stashed each action item as a task_queue row whose
``result`` JSON looks like ``{"task","owner","due_date","source_note"}``.
This moves them into the new action_lifecycle FSM table, running them through
the quality gate first (PRD §9): self-owner normalization, past-due drop,
trivial demotion, duplicate collapse, ontology layer tag.

Idempotency: refuses to apply if action_lifecycle already has rows (the
migration is meant to run once, on an empty table). Use --force to override.

Usage:
  python scripts/migrate_task_queue_to_actions.py            # dry-run
  python scripts/migrate_task_queue_to_actions.py --apply    # write rows
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from datetime import date, datetime
from pathlib import Path

import aiosqlite

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from onlime.processors.action_quality import apply_quality_gate  # noqa: E402

DB_PATH = Path.home() / ".onlime" / "onlime.db"


async def _run(apply: bool, force: bool) -> None:
    mode = "APPLY" if apply else "DRY-RUN"
    print(f"[migrate] mode={mode} db={DB_PATH}")

    async with aiosqlite.connect(str(DB_PATH)) as db:
        db.row_factory = aiosqlite.Row

        existing = (await (await db.execute(
            "SELECT COUNT(*) FROM action_lifecycle"
        )).fetchone())[0]
        if existing and apply and not force:
            print(f"[migrate] ABORT — action_lifecycle already has {existing} rows. "
                  f"Use --force to override.")
            return

        rows = await (await db.execute(
            "SELECT id, input_path, status, created_at, result "
            "FROM task_queue WHERE task_type='action_item'"
        )).fetchall()
        print(f"[migrate] task_queue action_item rows: {len(rows)}")

        # Parse legacy result JSON → extraction-shaped items, keep created_at.
        items: list[dict] = []
        for row in rows:
            data: dict = {}
            if row["result"]:
                try:
                    data = json.loads(row["result"])
                except (json.JSONDecodeError, TypeError):
                    pass
            task = (data.get("task") or data.get("task_text") or "").strip()
            if not task:
                continue
            items.append({
                "task": task,
                "owner": data.get("owner") or "",
                "due_date": data.get("due_date") or data.get("due_at") or "",
                "source_note": data.get("source_note") or "",
                "source_note_path": data.get("source_note_path") or row["input_path"],
                "_created": (row["created_at"] or "")[:10] or date.today().isoformat(),
            })

        # Quality gate (dedup + normalize + tag).
        cleaned = apply_quality_gate(items)
        print(f"[migrate] after quality gate: {len(cleaned)} "
              f"(removed {len(items) - len(cleaned)} dup/empty)")
        print(f"[migrate] layers: {dict(Counter(i['layer'] for i in cleaned).most_common())}")
        print(f"[migrate] self-owned (내 할일): {sum(1 for i in cleaned if not i['owner'])}, "
              f"delegated: {sum(1 for i in cleaned if i['owner'])}, "
              f"trivial(low): {sum(1 for i in cleaned if i['trivial'])}, "
              f"with future due: {sum(1 for i in cleaned if i['due_date'])}")

        if not apply:
            for i in cleaned[:8]:
                own = i["owner"] or "나"
                due = f" D:{i['due_date']}" if i["due_date"] else ""
                print(f"  WOULD INSERT [{i['layer']}] @{own}{due} {i['task'][:50]}")
            print(f"  ... ({len(cleaned)} total)")
            return

        now = datetime.now().isoformat()
        inserted = 0
        for i in cleaned:
            await db.execute(
                """INSERT INTO action_lifecycle
                   (task_text, state, owner, priority, source_note_path,
                    due_at, notes, created_at, updated_at)
                   VALUES (?, 'open', ?, ?, ?, ?, ?, ?, ?)""",
                (
                    i["task"],
                    i["owner"] or None,            # "" → NULL = self
                    i["priority"],
                    i.get("source_note_path"),
                    i["due_date"] or None,
                    f"layer:{i['layer']}",          # stash layer for briefing
                    i.get("_created") or now,
                    now,
                ),
            )
            inserted += 1
        await db.commit()
        print(f"[migrate] done — inserted {inserted} rows into action_lifecycle")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Write rows (default: dry-run)")
    parser.add_argument("--force", action="store_true", help="Insert even if table non-empty")
    args = parser.parse_args()
    asyncio.run(_run(apply=args.apply, force=args.force))


if __name__ == "__main__":
    main()
