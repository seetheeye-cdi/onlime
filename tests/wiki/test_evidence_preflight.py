from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from onlime.wiki.evidence import bounded_evidence
from onlime.wiki.preflight import run_preflight
from onlime.wiki.redaction import index_path
from onlime.wiki.registry import KnowledgeRegistryError, sha256_file

from .helpers import manifest_entry, write_manifest


def _build_matching_fts(registry) -> None:
    connection = sqlite3.connect(registry.db_path)
    connection.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS vault_fts USING fts5(
            path, title, content, category, updated_at UNINDEXED,
            tokenize='unicode61'
        )
        """
    )
    connection.execute("DELETE FROM vault_fts")
    rows = connection.execute(
        "SELECT path FROM knowledge_sources WHERE status != 'removed'"
    ).fetchall()
    for (relative,) in rows:
        connection.execute(
            "INSERT INTO vault_fts(path,title,content,category,updated_at) VALUES(?,?,?,?,?)",
            (index_path(relative), Path(relative).stem, "safe body", "", "2026-07-20"),
        )
    connection.commit()
    connection.close()


def test_bounded_tiro_recording_evidence_redacts_and_attributes(registry, vault: Path) -> None:
    source = vault / "1.INPUT/Recording/call.md"
    source.write_text(
        "---\nid: tiro:call-1\nattendees: [Alice]\n---\n"
        "# Call\n## Tiro 요약\nAI가 만든 요약\n"
        "## 대화 전문\n정치 제품은 7월에 시작합니다. person@example.com 010-1234-5678\n",
        encoding="utf-8",
    )

    result = bounded_evidence(
        registry,
        "1.INPUT/Recording/call.md",
        "정치 제품",
        max_chars=1_000,
    )

    rendered = json.dumps(result, ensure_ascii=False)
    assert result["source_trust"] == "attributed_record"
    assert result["grounded_claim"].startswith("Tiro 전사에서 화자 미상 참석자가")
    assert "person@example.com" not in rendered
    assert "010-1234-5678" not in rendered
    assert sum(len(item["text"]) for item in result["excerpts"]) <= 1_000


def test_evidence_rejects_ai_and_outside_paths(registry, vault: Path, tmp_path: Path) -> None:
    ai = vault / "1.INPUT/Article/ai.md"
    ai.write_text("---\ngenerated_by: Claude\n---\n# Claim\n", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("# Outside\n", encoding="utf-8")

    with pytest.raises(KnowledgeRegistryError, match="cannot be used"):
        bounded_evidence(registry, "1.INPUT/Article/ai.md", "Claim")
    with pytest.raises(KnowledgeRegistryError):
        bounded_evidence(registry, str(outside), "Outside")


def test_clean_preflight_is_ready_and_does_not_modify_db_or_vault(registry, vault: Path) -> None:
    source = vault / "1.INPUT/Article/source.md"
    source.write_text("---\ntitle: Source\n---\n# Source\nunique input\n", encoding="utf-8")
    output = vault / "2.OUTPUT/Projects/output.md"
    output.write_text("---\ntitle: Output\n---\n# Output\nunique output\n", encoding="utf-8")
    write_manifest(
        vault,
        {"1.INPUT/Article/source.md": manifest_entry(source)},
    )
    registry.scan()
    _build_matching_fts(registry)
    db_before = registry.db_path.read_bytes()
    source_before = sha256_file(source)
    output_before = sha256_file(output)

    report = run_preflight(registry)

    assert report["ready"] is True
    assert report["read_only"] is True
    assert report["blockers"] == {}
    assert registry.db_path.read_bytes() == db_before
    assert sha256_file(source) == source_before
    assert sha256_file(output) == output_before


def test_preflight_reports_every_blocker_without_sensitive_values(registry, vault: Path) -> None:
    first = vault / "1.INPUT/Article/first.md"
    first.write_text("# Same\nperson@example.com 900101-1234567\n", encoding="utf-8")
    duplicate = vault / "2.OUTPUT/Projects/duplicate.md"
    duplicate.write_text(first.read_text(encoding="utf-8"), encoding="utf-8")
    invalid = vault / "1.INPUT/Article/invalid.md"
    invalid.write_text("---\na: [\n---\n", encoding="utf-8")
    large = vault / "2.OUTPUT/Projects/large.md"
    large.write_text("x" * 2_100, encoding="utf-8")
    write_manifest(vault, {"1.INPUT/Article/first.md": manifest_entry(first)})
    registry.scan()

    report = run_preflight(registry)
    rendered = json.dumps(report, ensure_ascii=False)

    assert report["ready"] is False
    assert report["duplicates"]["exact"]["groups"] >= 1
    assert report["duplicates"]["normalized"]["groups"] >= 1
    assert report["sensitive"]["body_files"]["email"] >= 1
    assert report["sensitive"]["body_files"]["rrn"] >= 1
    assert report["yaml_errors"]
    assert report["oversized"]
    assert report["search_parity"]["table_missing"] is True
    assert "person@example.com" not in rendered
    assert "900101-1234567" not in rendered
