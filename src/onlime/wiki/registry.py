"""SQLite-backed registry for immutable vault sources and derived outputs."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
import unicodedata
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Iterable, Sequence

from onlime.wiki.redaction import detect_sensitive, redact_text
from onlime.wiki.schema import KNOWLEDGE_SCHEMA
from onlime.wiki.trust import (
    classify_source_trust,
    frontmatter_error,
    parse_frontmatter,
)

_ALLOWED_STATUS = {
    "backlog",
    "new",
    "processed",
    "changed",
    "removed",
    "quarantined",
}
_FRONTMATTER_RE = re.compile(r"\A---\s*\n.*?\n---\s*(?:\n|\Z)", re.DOTALL)
_DATE_RE = re.compile(r"(?<!\d)(20\d{2}-\d{2}-\d{2})(?!\d)")


class KnowledgeRegistryError(RuntimeError):
    """Raised when a registry operation would violate a safety boundary."""


def iso_now() -> str:
    """Return a timezone-aware local timestamp."""

    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    """Hash a file without loading it all into memory."""

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalized_content_hash(text: str) -> str:
    """Hash semantically normalized Markdown for duplicate detection."""

    body = _FRONTMATTER_RE.sub("", text, count=1)
    normalized = unicodedata.normalize("NFKC", body)
    normalized = "\n".join(line.rstrip() for line in normalized.splitlines())
    normalized = re.sub(r"\s+", " ", normalized).strip().casefold()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _merge_sensitive(*reports: dict[str, int]) -> dict[str, int]:
    keys = {key for report in reports for key in report}
    return {key: sum(report.get(key, 0) for report in reports) for key in sorted(keys)}


class KnowledgeRegistry:
    """Track source identity, trust, processing state, and ingest history."""

    def __init__(
        self,
        db_path: Path,
        vault_root: Path,
        *,
        input_roots: Sequence[str] = ("1.INPUT",),
        output_roots: Sequence[str] = ("2.OUTPUT",),
        wiki_root: str = "2.OUTPUT/Wiki",
        manifest_path: str = "0.SYSTEM/LLM-Wiki/.state/source-manifest.json",
        max_file_bytes: int = 1_000_000,
    ) -> None:
        self.db_path = db_path.expanduser()
        self.vault_root = vault_root.expanduser().resolve()
        self.input_roots = tuple(dict.fromkeys(input_roots))
        self.output_roots = tuple(dict.fromkeys(output_roots))
        self.wiki_root = wiki_root
        self.manifest_relative_path = manifest_path
        self.max_file_bytes = max_file_bytes
        if max_file_bytes < 1:
            raise ValueError("max_file_bytes must be positive")
        if not self.vault_root.is_dir():
            raise KnowledgeRegistryError(f"Vault directory does not exist: {self.vault_root}")
        for root in (*self.input_roots, *self.output_roots, self.wiki_root, self.manifest_relative_path):
            self._resolve(root)

    def connect(self) -> sqlite3.Connection:
        """Open the Onlime DB and install idempotent registry tables."""

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=5000")
        connection.executescript(KNOWLEDGE_SCHEMA)
        connection.commit()
        return connection

    def _resolve(self, relative_path: str | Path) -> Path:
        value = Path(relative_path)
        if value.is_absolute():
            candidate = value.resolve()
        else:
            candidate = (self.vault_root / value).resolve()
        try:
            candidate.relative_to(self.vault_root)
        except ValueError as exc:
            raise KnowledgeRegistryError(f"Refusing path outside vault: {candidate}") from exc
        return candidate

    def _relative(self, path: Path) -> str:
        return path.resolve().relative_to(self.vault_root).as_posix()

    def _root_for(self, relative: str) -> tuple[str, str] | None:
        path = self._resolve(relative)
        for root in self.input_roots:
            if path.is_relative_to(self._resolve(root)):
                return root, "input"
        for root in self.output_roots:
            if path.is_relative_to(self._resolve(root)):
                return root, "output"
        return None

    def _read_text(self, path: Path) -> str:
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                return handle.read(self.max_file_bytes + 1)
        except OSError as exc:
            raise KnowledgeRegistryError(f"Cannot read source: {path}") from exc

    def _observed_date(self, relative: str, text: str, mtime_ns: int) -> str:
        metadata = parse_frontmatter(text)
        for key in ("date", "created", "recorded_at", "meeting_date", "updated"):
            value = str(metadata.get(key) or "")
            match = _DATE_RE.search(value)
            if match:
                return match.group(1)
        match = _DATE_RE.search(Path(relative).name)
        if match:
            return match.group(1)
        return dt.datetime.fromtimestamp(mtime_ns / 1_000_000_000).astimezone().date().isoformat()

    def _source_values(
        self,
        *,
        relative: str,
        source_root: str,
        layer: str,
        path: Path,
        text: str,
        digest: str,
        status: str,
        processed_sha256: str | None,
        first_seen: str,
        last_seen: str,
        quarantine_reason: str | None = None,
    ) -> dict[str, Any]:
        stat = path.stat()
        trust = classify_source_trust(relative, text)
        yaml_problem = frontmatter_error(text)
        reason = quarantine_reason or (f"invalid_yaml:{yaml_problem}" if yaml_problem else None)
        if reason:
            status = "quarantined"
        sensitive = _merge_sensitive(detect_sensitive(relative), detect_sensitive(text))
        normalized_hash = (
            digest if stat.st_size > self.max_file_bytes else normalized_content_hash(text)
        )
        return {
            "path": relative,
            "source_root": source_root,
            "layer": layer,
            "sha256": digest,
            "normalized_sha256": normalized_hash,
            "size_bytes": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "observed_date": self._observed_date(relative, text, stat.st_mtime_ns),
            "source_trust": trust.source_trust.value,
            "trust_note": trust.trust_note,
            "status": status,
            "processed_sha256": processed_sha256,
            "first_seen_at": first_seen,
            "last_seen_at": last_seen,
            "removed_at": None,
            "quarantine_reason": reason,
            "sensitive_json": json.dumps(sensitive, ensure_ascii=False, sort_keys=True),
            "yaml_error": yaml_problem,
        }

    @staticmethod
    def _upsert_source(connection: sqlite3.Connection, values: dict[str, Any]) -> None:
        columns = tuple(values)
        placeholders = ",".join("?" for _ in columns)
        updates = ",".join(f"{column}=excluded.{column}" for column in columns if column != "path")
        connection.execute(
            f"INSERT INTO knowledge_sources ({','.join(columns)}) VALUES ({placeholders}) "
            f"ON CONFLICT(path) DO UPDATE SET {updates}",
            tuple(values[column] for column in columns),
        )

    def import_manifest_if_empty(self, connection: sqlite3.Connection) -> int:
        """Import the legacy source manifest once, preserving processed hashes."""

        row = connection.execute("SELECT COUNT(*) FROM knowledge_sources").fetchone()
        if row and int(row[0]) > 0:
            return 0
        manifest_path = self._resolve(self.manifest_relative_path)
        if not manifest_path.is_file():
            return 0
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise KnowledgeRegistryError(f"Cannot read legacy manifest: {exc}") from exc
        files = payload.get("files")
        if not isinstance(files, dict):
            raise KnowledgeRegistryError("Legacy manifest files field must be an object")

        imported = 0
        stamp = iso_now()
        with connection:
            for relative, raw_entry in files.items():
                if not isinstance(relative, str) or not isinstance(raw_entry, dict):
                    continue
                root = self._root_for(relative)
                if root is None:
                    continue
                source_root, layer = root
                path = self._resolve(relative)
                if not path.is_file() or path.suffix.casefold() != ".md":
                    continue
                text = self._read_text(path)
                digest = sha256_file(path)
                status = str(raw_entry.get("status") or "backlog")
                if status not in _ALLOWED_STATUS:
                    status = "backlog"
                processed_sha = raw_entry.get("processed_sha256")
                if processed_sha == digest:
                    status = "processed"
                elif status == "processed" or (
                    raw_entry.get("sha256") and raw_entry.get("sha256") != digest
                ):
                    status = "changed"
                values = self._source_values(
                    relative=relative,
                    source_root=source_root,
                    layer=layer,
                    path=path,
                    text=text,
                    digest=digest,
                    status=status,
                    processed_sha256=str(processed_sha) if processed_sha else None,
                    first_seen=str(raw_entry.get("first_seen") or stamp),
                    last_seen=str(raw_entry.get("last_seen") or stamp),
                    quarantine_reason=(
                        f"oversized:{path.stat().st_size}>{self.max_file_bytes}"
                        if path.stat().st_size > self.max_file_bytes
                        else None
                    ),
                )
                self._upsert_source(connection, values)
                pages = raw_entry.get("wiki_pages")
                if status == "processed" and isinstance(pages, list):
                    connection.execute(
                        """
                        INSERT INTO knowledge_ingests
                            (source_path, source_sha256, processed_at, wiki_pages_json, run_id)
                        VALUES (?, ?, ?, ?, NULL)
                        """,
                        (
                            relative,
                            digest,
                            str(raw_entry.get("processed_at") or stamp),
                            json.dumps([str(page) for page in pages], ensure_ascii=False),
                        ),
                    )
                imported += 1
        return imported

    def _iter_root_markdown(self, root: str) -> Iterable[Path]:
        root_path = self._resolve(root)
        if not root_path.exists():
            return
        if root_path.is_file():
            if root_path.suffix.casefold() == ".md":
                yield root_path
            return
        for path in sorted(root_path.rglob("*.md")):
            try:
                relative_parts = path.relative_to(root_path).parts
                if path.is_file() and not any(part.startswith(".") for part in relative_parts):
                    resolved = path.resolve()
                    resolved.relative_to(self.vault_root)
                    yield resolved
            except (OSError, ValueError):
                continue

    def scan(self, *, baseline: bool = False) -> dict[str, Any]:
        """Register input and output Markdown without modifying either layer."""

        connection = self.connect()
        started = iso_now()
        run_id = f"scan-{uuid.uuid4()}"
        try:
            imported = self.import_manifest_if_empty(connection)
            prior_by_layer = {
                layer: int(
                    connection.execute(
                        "SELECT COUNT(*) FROM knowledge_sources WHERE layer=?",
                        (layer,),
                    ).fetchone()[0]
                )
                for layer in ("input", "output")
            }
            seen: set[str] = set()
            oversized: list[str] = []
            quarantined: list[dict[str, str]] = []
            missing_roots: list[str] = []
            stamp = iso_now()
            connection.execute(
                """
                INSERT INTO knowledge_runs(run_id, operation, status, started_at)
                VALUES (?, 'scan', 'running', ?)
                """,
                (run_id, started),
            )

            for layer, roots in (("input", self.input_roots), ("output", self.output_roots)):
                for root in roots:
                    if not self._resolve(root).exists():
                        missing_roots.append(root)
                        continue
                    layer_baseline = baseline or prior_by_layer[layer] == 0
                    for path in self._iter_root_markdown(root):
                        relative = self._relative(path)
                        if relative in seen:
                            continue
                        seen.add(relative)
                        existing = connection.execute(
                            "SELECT * FROM knowledge_sources WHERE path=?",
                            (relative,),
                        ).fetchone()
                        digest = sha256_file(path)
                        text = self._read_text(path)
                        size = path.stat().st_size
                        quarantine_reason = (
                            f"oversized:{size}>{self.max_file_bytes}"
                            if size > self.max_file_bytes
                            else None
                        )
                        if quarantine_reason:
                            oversized.append(redact_text(relative))

                        processed_sha = existing["processed_sha256"] if existing else None
                        if quarantine_reason or frontmatter_error(text):
                            status = "quarantined"
                        elif existing is None:
                            status = "backlog" if layer_baseline else "new"
                        elif existing["sha256"] != digest or existing["status"] == "removed":
                            status = "changed"
                        elif processed_sha == digest:
                            status = "processed"
                        elif existing["status"] in {"backlog", "new", "changed"}:
                            status = str(existing["status"])
                        else:
                            status = "backlog"

                        values = self._source_values(
                            relative=relative,
                            source_root=root,
                            layer=layer,
                            path=path,
                            text=text,
                            digest=digest,
                            status=status,
                            processed_sha256=processed_sha,
                            first_seen=str(existing["first_seen_at"]) if existing else stamp,
                            last_seen=stamp,
                            quarantine_reason=quarantine_reason,
                        )
                        self._upsert_source(connection, values)
                        if values["status"] == "quarantined":
                            quarantined.append(
                                {
                                    "path": redact_text(relative),
                                    "reason": str(values["quarantine_reason"]),
                                }
                            )

            existing_rows = connection.execute(
                "SELECT path, source_root FROM knowledge_sources WHERE status != 'removed'"
            ).fetchall()
            missing_root_set = set(missing_roots)
            for row in existing_rows:
                if row["path"] not in seen and row["source_root"] not in missing_root_set:
                    connection.execute(
                        """
                        UPDATE knowledge_sources
                        SET status='removed', removed_at=?, last_seen_at=?
                        WHERE path=?
                        """,
                        (stamp, stamp, row["path"]),
                    )

            counts = {
                row["status"]: int(row["count"])
                for row in connection.execute(
                    "SELECT status, COUNT(*) AS count FROM knowledge_sources GROUP BY status"
                ).fetchall()
            }
            details = {
                "counts": {status: counts.get(status, 0) for status in sorted(_ALLOWED_STATUS)},
                "manifest_imported": imported,
                "oversized": oversized,
                "quarantined": quarantined,
                "missing_roots": missing_roots,
            }
            connection.execute(
                """
                UPDATE knowledge_runs
                SET status='completed', completed_at=?, details_json=?
                WHERE run_id=?
                """,
                (iso_now(), json.dumps(details, ensure_ascii=False, sort_keys=True), run_id),
            )
            connection.commit()
            return {"run_id": run_id, **details}
        except Exception as exc:
            connection.rollback()
            try:
                connection.execute(
                    """
                    INSERT OR REPLACE INTO knowledge_runs
                        (run_id, operation, status, started_at, completed_at, details_json)
                    VALUES (?, 'scan', 'failed', ?, ?, ?)
                    """,
                    (
                        run_id,
                        started,
                        iso_now(),
                        json.dumps({"error_type": type(exc).__name__}, sort_keys=True),
                    ),
                )
                connection.commit()
            except sqlite3.Error:
                connection.rollback()
            raise
        finally:
            connection.close()

    def status(self) -> dict[str, Any]:
        """Return registry, FTS, and most-recent-run status."""

        connection = self.connect()
        try:
            imported = self.import_manifest_if_empty(connection)
            counts = {
                row["status"]: int(row["count"])
                for row in connection.execute(
                    "SELECT status, COUNT(*) AS count FROM knowledge_sources GROUP BY status"
                ).fetchall()
            }
            layers = {
                row["layer"]: int(row["count"])
                for row in connection.execute(
                    "SELECT layer, COUNT(*) AS count FROM knowledge_sources GROUP BY layer"
                ).fetchall()
            }
            last_run = connection.execute(
                """
                SELECT run_id, operation, status, started_at, completed_at
                FROM knowledge_runs ORDER BY started_at DESC LIMIT 1
                """
            ).fetchone()
            fts_exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vault_fts'"
            ).fetchone()
            fts_count = (
                int(connection.execute("SELECT COUNT(*) FROM vault_fts").fetchone()[0])
                if fts_exists
                else 0
            )
            return {
                "registry_total": sum(counts.values()),
                "counts": {status: counts.get(status, 0) for status in sorted(_ALLOWED_STATUS)},
                "layers": {"input": layers.get("input", 0), "output": layers.get("output", 0)},
                "fts_count": fts_count,
                "manifest_imported": imported,
                "last_run": dict(last_run) if last_run else None,
            }
        finally:
            connection.close()

    def pending(
        self,
        *,
        statuses: Sequence[str] = ("new", "changed", "backlog"),
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        """Return a deterministic review queue without exposing sensitive paths."""

        invalid = set(statuses) - _ALLOWED_STATUS
        if invalid:
            raise KnowledgeRegistryError(f"Unknown status: {', '.join(sorted(invalid))}")
        if not statuses:
            raise KnowledgeRegistryError("At least one status is required")
        if not 1 <= limit <= 1000:
            raise KnowledgeRegistryError("limit must be 1..1000")
        connection = self.connect()
        try:
            self.import_manifest_if_empty(connection)
            placeholders = ",".join("?" for _ in statuses)
            rows = connection.execute(
                f"""
                SELECT path, status, layer, sha256, size_bytes, observed_date,
                       source_trust, first_seen_at
                FROM knowledge_sources
                WHERE status IN ({placeholders})
                ORDER BY
                    CASE status WHEN 'new' THEN 0 WHEN 'changed' THEN 1 ELSE 2 END,
                    observed_date DESC, first_seen_at DESC, path
                LIMIT ?
                """,
                (*statuses, limit),
            ).fetchall()
            return [
                {
                    **dict(row),
                    "path": redact_text(str(row["path"])),
                }
                for row in rows
            ]
        finally:
            connection.close()

    def mark_processed(self, source: str, wiki_pages: Sequence[str]) -> dict[str, Any]:
        """Mark an unchanged input source after validating existing Wiki pages."""

        source_path = self._resolve(source)
        source_relative = self._relative(source_path)
        if not any(source_path.is_relative_to(self._resolve(root)) for root in self.input_roots):
            raise KnowledgeRegistryError("Only configured input sources can be marked processed")
        if not source_path.is_file() or source_path.suffix.casefold() != ".md":
            raise KnowledgeRegistryError("Source must be an existing Markdown file")
        if not wiki_pages:
            raise KnowledgeRegistryError("At least one existing Wiki page is required")

        validated_pages: list[str] = []
        wiki_root = self._resolve(self.wiki_root)
        for page in wiki_pages:
            page_path = self._resolve(page)
            if not page_path.is_relative_to(wiki_root):
                raise KnowledgeRegistryError(f"Wiki page is outside {self.wiki_root}: {page}")
            if not page_path.is_file() or page_path.suffix.casefold() != ".md":
                raise KnowledgeRegistryError(f"Wiki page does not exist: {page}")
            validated_pages.append(self._relative(page_path))

        connection = self.connect()
        run_id = f"mark-{uuid.uuid4()}"
        stamp = iso_now()
        try:
            self.import_manifest_if_empty(connection)
            row = connection.execute(
                "SELECT * FROM knowledge_sources WHERE path=?",
                (source_relative,),
            ).fetchone()
            if row is None:
                raise KnowledgeRegistryError("Source is not registered; run wiki scan first")
            if row["status"] in {"removed", "quarantined"}:
                raise KnowledgeRegistryError(f"Source status cannot be processed: {row['status']}")
            digest = sha256_file(source_path)
            if digest != row["sha256"]:
                raise KnowledgeRegistryError("Source changed since scan; run wiki scan again")

            pages = sorted(set(validated_pages))
            with connection:
                connection.execute(
                    """
                    INSERT INTO knowledge_runs
                        (run_id, operation, status, started_at, completed_at, details_json)
                    VALUES (?, 'mark', 'completed', ?, ?, ?)
                    """,
                    (
                        run_id,
                        stamp,
                        stamp,
                        json.dumps(
                            {"source": redact_text(source_relative), "wiki_pages": len(pages)},
                            ensure_ascii=False,
                        ),
                    ),
                )
                connection.execute(
                    """
                    UPDATE knowledge_sources
                    SET status='processed', processed_sha256=?, last_seen_at=?,
                        quarantine_reason=NULL, yaml_error=NULL
                    WHERE path=?
                    """,
                    (digest, stamp, source_relative),
                )
                connection.execute(
                    """
                    INSERT INTO knowledge_ingests
                        (source_path, source_sha256, processed_at, wiki_pages_json, run_id)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        source_relative,
                        digest,
                        stamp,
                        json.dumps(pages, ensure_ascii=False),
                        run_id,
                    ),
                )
            return {
                "run_id": run_id,
                "path": redact_text(source_relative),
                "status": "processed",
                "sha256": digest,
                "wiki_pages": [redact_text(page) for page in pages],
            }
        finally:
            connection.close()


def registry_duplicate_summary(connection: sqlite3.Connection) -> dict[str, int]:
    """Return exact and normalized duplicate group/file counts."""

    result: dict[str, int] = {}
    for label, column in (("exact", "sha256"), ("normalized", "normalized_sha256")):
        rows = connection.execute(
            f"""
            SELECT COUNT(*) AS count FROM knowledge_sources
            WHERE status != 'removed'
            GROUP BY {column} HAVING COUNT(*) > 1
            """
        ).fetchall()
        result[f"{label}_groups"] = len(rows)
        result[f"{label}_files"] = sum(int(row["count"]) for row in rows)
    return result


def sensitive_file_counts(rows: Iterable[sqlite3.Row]) -> dict[str, int]:
    """Aggregate per-file sensitive flags from registry rows."""

    totals: Counter[str] = Counter()
    for row in rows:
        try:
            report = json.loads(row["sensitive_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(report, dict):
            for key, count in report.items():
                if isinstance(count, int) and count > 0:
                    totals[str(key)] += 1
    return dict(sorted(totals.items()))
