from __future__ import annotations

import json
from pathlib import Path

from onlime.wiki.registry import sha256_file


def write_manifest(vault: Path, entries: dict[str, dict[str, object]]) -> None:
    target = vault / "0.SYSTEM/LLM-Wiki/.state/source-manifest.json"
    target.write_text(
        json.dumps(
            {
                "version": 1,
                "initialized_at": "2026-07-19T00:00:00+09:00",
                "last_scanned_at": "2026-07-19T00:00:00+09:00",
                "files": entries,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def manifest_entry(path: Path, *, status: str = "backlog") -> dict[str, object]:
    digest = sha256_file(path)
    return {
        "sha256": digest,
        "size": path.stat().st_size,
        "mtime_ns": path.stat().st_mtime_ns,
        "first_seen": "2026-07-19T00:00:00+09:00",
        "last_seen": "2026-07-19T00:00:00+09:00",
        "status": status,
        "processed_sha256": digest if status == "processed" else None,
        "processed_at": "2026-07-19T01:00:00+09:00" if status == "processed" else None,
        "wiki_pages": ["2.OUTPUT/Wiki/Concepts/Existing.md"] if status == "processed" else [],
    }
