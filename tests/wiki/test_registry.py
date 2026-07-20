from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from onlime.state.store import StateStore
from onlime.wiki.registry import KnowledgeRegistryError, sha256_file

from .helpers import manifest_entry, write_manifest


def test_manifest_import_scan_and_state_transitions(registry, vault: Path) -> None:
    existing = vault / "1.INPUT/Article/existing.md"
    existing.write_text("# Existing\n", encoding="utf-8")
    new_input = vault / "1.INPUT/Article/new.md"
    new_input.write_text("# New\n", encoding="utf-8")
    output = vault / "2.OUTPUT/Projects/plan.md"
    output.write_text("# Plan\n", encoding="utf-8")
    wiki_page = vault / "2.OUTPUT/Wiki/Concepts/Existing.md"
    wiki_page.write_text("# Existing wiki\n", encoding="utf-8")
    write_manifest(
        vault,
        {
            "1.INPUT/Article/existing.md": manifest_entry(existing, status="processed"),
        },
    )
    before = {path: path.read_bytes() for path in (existing, new_input, output)}

    report = registry.scan()

    assert report["manifest_imported"] == 1
    connection = sqlite3.connect(registry.db_path)
    connection.row_factory = sqlite3.Row
    rows = {
        row["path"]: dict(row)
        for row in connection.execute("SELECT * FROM knowledge_sources").fetchall()
    }
    ingests = connection.execute("SELECT COUNT(*) FROM knowledge_ingests").fetchone()[0]
    connection.close()
    assert rows["1.INPUT/Article/existing.md"]["status"] == "processed"
    assert rows["1.INPUT/Article/new.md"]["status"] == "new"
    assert rows["2.OUTPUT/Projects/plan.md"]["status"] == "backlog"
    assert rows["2.OUTPUT/Projects/plan.md"]["source_trust"] == "derived_output"
    assert ingests == 1
    assert {path: path.read_bytes() for path in before} == before

    new_input.write_text("# Changed\n", encoding="utf-8")
    changed = registry.scan()
    assert changed["counts"]["changed"] == 1


def test_oversized_and_invalid_yaml_are_quarantined(registry, vault: Path) -> None:
    oversized = vault / "1.INPUT/Article/large.md"
    oversized.write_text("x" * 2_100, encoding="utf-8")
    invalid = vault / "1.INPUT/Article/yaml.md"
    invalid.write_text("---\na: [\n---\n# Bad\n", encoding="utf-8")

    report = registry.scan(baseline=True)

    assert report["counts"]["quarantined"] == 2
    assert report["oversized"] == ["1.INPUT/Article/large.md"]
    assert {item["path"] for item in report["quarantined"]} == {
        "1.INPUT/Article/large.md",
        "1.INPUT/Article/yaml.md",
    }


def test_mark_requires_unchanged_input_and_existing_wiki_page(registry, vault: Path) -> None:
    source = vault / "1.INPUT/Article/source.md"
    source.write_text("# Source\n", encoding="utf-8")
    page = vault / "2.OUTPUT/Wiki/Concepts/Page.md"
    page.write_text("# Page\n", encoding="utf-8")
    registry.scan(baseline=True)

    result = registry.mark_processed(
        "1.INPUT/Article/source.md",
        ["2.OUTPUT/Wiki/Concepts/Page.md"],
    )
    assert result["status"] == "processed"
    assert result["sha256"] == sha256_file(source)

    with pytest.raises(KnowledgeRegistryError, match="Only configured input"):
        registry.mark_processed(
            "2.OUTPUT/Wiki/Concepts/Page.md",
            ["2.OUTPUT/Wiki/Concepts/Page.md"],
        )
    source.write_text("# Changed after scan\n", encoding="utf-8")
    with pytest.raises(KnowledgeRegistryError, match="changed since scan"):
        registry.mark_processed(
            "1.INPUT/Article/source.md",
            ["2.OUTPUT/Wiki/Concepts/Page.md"],
        )


async def test_state_store_installs_knowledge_tables(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    await store.open()
    try:
        rows = await (
            await store.db.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type='table' AND name LIKE 'knowledge_%'
                ORDER BY name
                """
            )
        ).fetchall()
        assert [row["name"] for row in rows] == [
            "knowledge_ingests",
            "knowledge_runs",
            "knowledge_sources",
        ]
    finally:
        await store.close()
