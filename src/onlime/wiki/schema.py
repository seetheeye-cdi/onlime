"""SQLite schema owned by the Wiki knowledge registry."""

from __future__ import annotations

KNOWLEDGE_SCHEMA = """

CREATE TABLE IF NOT EXISTS knowledge_sources (
    path                TEXT PRIMARY KEY,
    source_root         TEXT NOT NULL,
    layer               TEXT NOT NULL
        CHECK(layer IN ('input', 'output')),
    sha256              TEXT NOT NULL,
    normalized_sha256   TEXT NOT NULL,
    size_bytes          INTEGER NOT NULL,
    mtime_ns            INTEGER NOT NULL,
    observed_date       TEXT,
    source_trust        TEXT NOT NULL,
    trust_note          TEXT NOT NULL,
    status              TEXT NOT NULL
        CHECK(status IN ('backlog','new','processed','changed','removed','quarantined')),
    processed_sha256    TEXT,
    first_seen_at       TEXT NOT NULL,
    last_seen_at        TEXT NOT NULL,
    removed_at          TEXT,
    quarantine_reason   TEXT,
    sensitive_json      TEXT NOT NULL DEFAULT '{}',
    yaml_error          TEXT
);

CREATE INDEX IF NOT EXISTS idx_knowledge_sources_status
    ON knowledge_sources(status, last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_knowledge_sources_layer
    ON knowledge_sources(layer, source_root);
CREATE INDEX IF NOT EXISTS idx_knowledge_sources_sha
    ON knowledge_sources(sha256);
CREATE INDEX IF NOT EXISTS idx_knowledge_sources_normalized_sha
    ON knowledge_sources(normalized_sha256);

CREATE TABLE IF NOT EXISTS knowledge_runs (
    run_id          TEXT PRIMARY KEY,
    operation       TEXT NOT NULL,
    status          TEXT NOT NULL,
    started_at      TEXT NOT NULL,
    completed_at    TEXT,
    details_json    TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_knowledge_runs_started
    ON knowledge_runs(started_at DESC);

CREATE TABLE IF NOT EXISTS knowledge_ingests (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    source_path         TEXT NOT NULL,
    source_sha256       TEXT NOT NULL,
    processed_at        TEXT NOT NULL,
    wiki_pages_json     TEXT NOT NULL DEFAULT '[]',
    run_id              TEXT,
    FOREIGN KEY(source_path) REFERENCES knowledge_sources(path),
    FOREIGN KEY(run_id) REFERENCES knowledge_runs(run_id)
);

CREATE INDEX IF NOT EXISTS idx_knowledge_ingests_source
    ON knowledge_ingests(source_path, processed_at DESC);
"""
