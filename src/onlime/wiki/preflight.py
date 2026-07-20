"""Read-only safety audit before any historical Wiki integration batch."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

from onlime.wiki.redaction import detect_sensitive, index_path, redact_text
from onlime.wiki.registry import KnowledgeRegistry, normalized_content_hash, sha256_file
from onlime.wiki.trust import frontmatter_error


def _markdown_files(registry: KnowledgeRegistry) -> Iterable[Path]:
    seen: set[Path] = set()
    for root in (*registry.input_roots, *registry.output_roots):
        for path in registry._iter_root_markdown(root):  # noqa: SLF001
            if path not in seen:
                seen.add(path)
                yield path


def _search_markdown_paths(registry: KnowledgeRegistry) -> set[str]:
    """Mirror ``VaultSearch.index_vault`` path selection without reading bodies."""

    paths: set[str] = set()
    for path in registry.vault_root.rglob("*.md"):
        try:
            relative = path.relative_to(registry.vault_root)
            if path.is_file() and not any(part.startswith(".") for part in relative.parts):
                paths.add(relative.as_posix())
        except OSError:
            continue
    return paths


def _count_sensitive_files(
    counter: Counter[str],
    report: dict[str, int],
) -> None:
    for kind, count in report.items():
        if count:
            counter[kind] += 1


def _duplicate_report(groups: dict[str, list[str]]) -> dict[str, Any]:
    duplicates = [paths for paths in groups.values() if len(paths) > 1]
    return {
        "groups": len(duplicates),
        "files": sum(len(paths) for paths in duplicates),
        "examples": [
            {
                "fingerprint": hashlib.sha256("|".join(sorted(paths)).encode()).hexdigest()[:12],
                "file_count": len(paths),
            }
            for paths in duplicates[:10]
        ],
    }


def _safe_set_examples(values: set[str], limit: int = 20) -> list[str]:
    return [redact_text(value) for value in sorted(values)[:limit]]


def _load_manifest(registry: KnowledgeRegistry) -> tuple[dict[str, Any], str | None]:
    path = registry._resolve(registry.manifest_relative_path)  # noqa: SLF001
    if not path.is_file():
        return {}, "manifest_missing"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}, "manifest_invalid"
    files = payload.get("files")
    if not isinstance(files, dict):
        return {}, "manifest_files_invalid"
    return files, None


def _readonly_connection(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.is_file():
        return None
    connection = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def run_preflight(registry: KnowledgeRegistry) -> dict[str, Any]:
    """Inspect vault/manifest/registry/FTS parity without modifying any state."""

    exact_groups: dict[str, list[str]] = defaultdict(list)
    normalized_groups: dict[str, list[str]] = defaultdict(list)
    filesystem_hashes: dict[str, str] = {}
    input_hashes: dict[str, str] = {}
    read_errors: list[str] = []
    oversized: list[str] = []
    yaml_errors: list[dict[str, str]] = []
    sensitive_path_files: Counter[str] = Counter()
    sensitive_body_files: Counter[str] = Counter()

    for path in _markdown_files(registry):
        relative = registry._relative(path)  # noqa: SLF001
        try:
            size = path.stat().st_size
            digest = sha256_file(path)
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                text = handle.read(registry.max_file_bytes + 1)
        except OSError:
            read_errors.append(redact_text(relative))
            continue
        filesystem_hashes[relative] = digest
        if any(path.is_relative_to(registry._resolve(root)) for root in registry.input_roots):  # noqa: SLF001
            input_hashes[relative] = digest
        exact_groups[digest].append(relative)
        normalized = digest if size > registry.max_file_bytes else normalized_content_hash(text)
        normalized_groups[normalized].append(relative)
        if size > registry.max_file_bytes:
            oversized.append(redact_text(relative))
        yaml_problem = frontmatter_error(text)
        if yaml_problem:
            yaml_errors.append({"path": redact_text(relative), "error": yaml_problem})
        _count_sensitive_files(sensitive_path_files, detect_sensitive(relative))
        _count_sensitive_files(sensitive_body_files, detect_sensitive(text))

    manifest_files, manifest_error = _load_manifest(registry)
    manifest_active = {
        str(path): entry
        for path, entry in manifest_files.items()
        if isinstance(entry, dict) and entry.get("status") != "removed"
    }
    manifest_paths = set(manifest_active)
    input_paths = set(input_hashes)
    manifest_hash_mismatch = {
        path
        for path in manifest_paths & input_paths
        if str(manifest_active[path].get("sha256") or "") != input_hashes[path]
    }
    manifest_parity = {
        "error": manifest_error,
        "missing_from_manifest": len(input_paths - manifest_paths),
        "stale_manifest_entries": len(manifest_paths - input_paths),
        "hash_mismatch": len(manifest_hash_mismatch),
        "missing_examples": _safe_set_examples(input_paths - manifest_paths),
        "stale_examples": _safe_set_examples(manifest_paths - input_paths),
    }

    registry_parity: dict[str, Any]
    search_parity: dict[str, Any]
    connection = _readonly_connection(registry.db_path)
    if connection is None:
        registry_parity = {
            "table_missing": True,
            "missing_from_registry": len(filesystem_hashes),
            "stale_registry_entries": 0,
            "hash_mismatch": 0,
        }
        search_parity = {
            "table_missing": True,
            "missing_from_search": len(filesystem_hashes),
            "stale_search_entries": 0,
        }
    else:
        try:
            source_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_sources'"
            ).fetchone()
            if source_table:
                source_rows = connection.execute(
                    "SELECT path, sha256 FROM knowledge_sources WHERE status != 'removed'"
                ).fetchall()
                source_hashes = {str(row["path"]): str(row["sha256"]) for row in source_rows}
                source_paths = set(source_hashes)
                registry_parity = {
                    "table_missing": False,
                    "missing_from_registry": len(set(filesystem_hashes) - source_paths),
                    "stale_registry_entries": len(source_paths - set(filesystem_hashes)),
                    "hash_mismatch": sum(
                        source_hashes[path] != filesystem_hashes[path]
                        for path in source_paths & set(filesystem_hashes)
                    ),
                    "missing_examples": _safe_set_examples(set(filesystem_hashes) - source_paths),
                    "stale_examples": _safe_set_examples(source_paths - set(filesystem_hashes)),
                }
            else:
                registry_parity = {
                    "table_missing": True,
                    "missing_from_registry": len(filesystem_hashes),
                    "stale_registry_entries": 0,
                    "hash_mismatch": 0,
                }

            fts_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vault_fts'"
            ).fetchone()
            if fts_table:
                search_paths = {
                    str(row[0])
                    for row in connection.execute("SELECT path FROM vault_fts").fetchall()
                }
                expected_search_paths = {
                    index_path(path) for path in _search_markdown_paths(registry)
                }
                search_parity = {
                    "table_missing": False,
                    "missing_from_search": len(expected_search_paths - search_paths),
                    "stale_search_entries": len(search_paths - expected_search_paths),
                    "missing_examples": _safe_set_examples(
                        expected_search_paths - search_paths
                    ),
                    "stale_examples": _safe_set_examples(
                        search_paths - expected_search_paths
                    ),
                }
            else:
                search_parity = {
                    "table_missing": True,
                    "missing_from_search": len(filesystem_hashes),
                    "stale_search_entries": 0,
                }
        finally:
            connection.close()

    duplicates = {
        "exact": _duplicate_report(exact_groups),
        "normalized": _duplicate_report(normalized_groups),
    }
    sensitive = {
        "path_files": dict(sorted(sensitive_path_files.items())),
        "body_files": dict(sorted(sensitive_body_files.items())),
        "path_total": sum(sensitive_path_files.values()),
        "body_total": sum(sensitive_body_files.values()),
    }
    blocker_counts = {
        "manifest_parity": (
            int(bool(manifest_error))
            + manifest_parity["missing_from_manifest"]
            + manifest_parity["stale_manifest_entries"]
            + manifest_parity["hash_mismatch"]
        ),
        "registry_parity": (
            int(registry_parity["table_missing"])
            + registry_parity["missing_from_registry"]
            + registry_parity["stale_registry_entries"]
            + registry_parity["hash_mismatch"]
        ),
        "search_parity": (
            int(search_parity["table_missing"])
            + search_parity["missing_from_search"]
            + search_parity["stale_search_entries"]
        ),
        "exact_duplicates": duplicates["exact"]["groups"],
        "normalized_duplicates": duplicates["normalized"]["groups"],
        "sensitive_values": sensitive["path_total"] + sensitive["body_total"],
        "yaml_errors": len(yaml_errors),
        "oversized": len(oversized),
        "read_errors": len(read_errors),
    }
    blockers = {key: count for key, count in blocker_counts.items() if count}
    return {
        "ready": not blockers,
        "read_only": True,
        "filesystem": {
            "markdown_files": len(filesystem_hashes),
            "input_files": len(input_hashes),
            "output_files": len(filesystem_hashes) - len(input_hashes),
        },
        "manifest_parity": manifest_parity,
        "registry_parity": registry_parity,
        "search_parity": search_parity,
        "duplicates": duplicates,
        "sensitive": sensitive,
        "yaml_errors": yaml_errors[:20],
        "oversized": oversized[:20],
        "read_errors": read_errors[:20],
        "blockers": blockers,
    }
