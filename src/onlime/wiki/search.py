"""Read-only search over the shared Onlime FTS index."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from onlime.wiki.redaction import index_path, redact_text
from onlime.wiki.registry import KnowledgeRegistry, KnowledgeRegistryError


def _fts_query(value: str, joiner: str = " AND ") -> str:
    tokens = re.findall(r"[0-9A-Za-z가-힣_]+", redact_text(value))
    if not tokens:
        raise KnowledgeRegistryError("Search query has no searchable characters")
    return joiner.join(f'"{token}"*' for token in tokens[:12])


def search_knowledge(
    registry: KnowledgeRegistry,
    query: str,
    *,
    scope: str = "all",
    limit: int = 10,
    include_internal_path: bool = False,
) -> list[dict[str, Any]]:
    """Search the existing redacted FTS and attach registry provenance."""

    if scope not in {"all", "input", "output", "wiki"}:
        raise KnowledgeRegistryError("scope must be all, input, output, or wiki")
    if not 1 <= limit <= 100:
        raise KnowledgeRegistryError("limit must be 1..100")
    if not registry.db_path.is_file():
        raise KnowledgeRegistryError("Onlime DB does not exist")

    connection = sqlite3.connect(registry.db_path)
    connection.row_factory = sqlite3.Row
    try:
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vault_fts'"
        ).fetchone()
        if not table:
            raise KnowledgeRegistryError("vault_fts is not built; run the vault index task")
        source_table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_sources'"
        ).fetchone()
        sources: dict[str, sqlite3.Row] = {}
        if source_table:
            for row in connection.execute(
                "SELECT path, layer, source_trust, trust_note, status FROM knowledge_sources"
            ).fetchall():
                sources[str(row["path"])] = row
                sources[index_path(str(row["path"]))] = row

        def execute(match: str) -> list[sqlite3.Row]:
            return connection.execute(
                """
                SELECT path, title,
                       snippet(vault_fts, 2, '→', '←', ' … ', 32) AS snippet,
                       rank
                FROM vault_fts
                WHERE vault_fts MATCH ?
                ORDER BY rank
                LIMIT ?
                """,
                (match, min(max(limit * 10, 50), 1000)),
            ).fetchall()

        rows = execute(_fts_query(query))
        if not rows and len(re.findall(r"[0-9A-Za-z가-힣_]+", query)) > 1:
            rows = execute(_fts_query(query, " OR "))

        results: list[dict[str, Any]] = []
        for row in rows:
            stored_path = str(row["path"])
            source = sources.get(stored_path)
            if source_table and source is None:
                continue
            actual_path = str(source["path"]) if source else stored_path
            layer = str(source["layer"]) if source else (
                "input" if actual_path.startswith("1.INPUT/") else "output"
            )
            is_wiki = actual_path.startswith(f"{registry.wiki_root.rstrip('/')}/")
            if scope == "input" and layer != "input":
                continue
            if scope == "output" and layer != "output":
                continue
            if scope == "wiki" and not is_wiki:
                continue
            result: dict[str, Any] = {
                "path": redact_text(actual_path),
                "title": redact_text(str(row["title"])),
                "snippet": redact_text(str(row["snippet"])),
                "rank": row["rank"],
                "layer": layer,
                "source_trust": str(source["source_trust"]) if source else "unregistered",
                "trust_note": str(source["trust_note"]) if source else "Registry provenance unavailable.",
                "status": str(source["status"]) if source else "unregistered",
            }
            if include_internal_path:
                result["_source_path"] = actual_path
            results.append(result)
            if len(results) >= limit:
                break
        return results
    finally:
        connection.close()
