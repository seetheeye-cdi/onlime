from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import aiosqlite
from click.testing import CliRunner

from onlime.config import Settings
from onlime.search.fts import VaultSearch
from onlime.wiki.commands import wiki
from onlime.wiki.prepare import prepare_socratic
from onlime.wiki.search import search_knowledge


async def test_vault_fts_persists_only_redacted_values(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    note = vault / "1.INPUT/010-1234-5678/person@example.com.md"
    note.parent.mkdir(parents=True)
    note.write_text(
        "# person@example.com\npassword=secretvalue\n900101-1234567\n",
        encoding="utf-8",
    )
    async with aiosqlite.connect(tmp_path / "fts.db") as connection:
        search = VaultSearch(connection)
        await search.ensure_schema()
        await search.index_file(note, vault)
        await connection.commit()
        row = await (
            await connection.execute("SELECT path,title,content,category FROM vault_fts")
        ).fetchone()

    persisted = "\n".join(str(value) for value in row)
    for value in (
        "010-1234-5678",
        "person@example.com",
        "secretvalue",
        "900101-1234567",
    ):
        assert value not in persisted


async def test_full_reindex_prunes_deleted_and_unredacted_rows(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    note = vault / "1.INPUT/Recording/010-1234-5678.md"
    note.parent.mkdir(parents=True)
    note.write_text("# current\n", encoding="utf-8")

    async with aiosqlite.connect(tmp_path / "fts.db") as connection:
        search = VaultSearch(connection)
        await search.ensure_schema()
        await connection.execute(
            """
            INSERT INTO vault_fts(path, title, content, category, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("deleted.md", "deleted", "stale secret", "", ""),
        )
        await connection.execute(
            """
            INSERT INTO vault_fts(path, title, content, category, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (note.relative_to(vault).as_posix(), note.stem, "old path", "", ""),
        )
        await connection.commit()

        assert await search.index_vault(vault) == 1
        rows = await (await connection.execute("SELECT path,content FROM vault_fts")).fetchall()

    assert len(rows) == 1
    assert "[REDACTED_PHONE]" in rows[0][0]
    assert rows[0][1] == "# current\n"


async def test_vault_fts_indexes_non_utf8_markdown_with_replacement(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    note = vault / "1.INPUT/Article/legacy.md"
    note.parent.mkdir(parents=True)
    note.write_bytes(b"# legacy\n\xff searchable")

    async with aiosqlite.connect(tmp_path / "fts.db") as connection:
        search = VaultSearch(connection)
        await search.ensure_schema()
        assert await search.index_vault(vault) == 1
        row = await (
            await connection.execute("SELECT content FROM vault_fts")
        ).fetchone()

    assert "searchable" in row[0]
    assert "\ufffd" in row[0]


async def test_search_and_prepare_share_registry_trust(registry, vault: Path) -> None:
    tiro = vault / "1.INPUT/Recording/tiro.md"
    tiro.write_text(
        "---\nid: tiro:test\n---\n# 정치 제품\n"
        "## 대화 전문\n정치 제품은 시민의 민원을 구조화합니다.\n",
        encoding="utf-8",
    )
    ai = vault / "1.INPUT/Article/ai.md"
    ai.write_text(
        "---\ngenerated_by: Claude\n---\n# 정치 제품 AI 메모\n정치 제품 가설\n",
        encoding="utf-8",
    )
    registry.scan(baseline=True)
    async with aiosqlite.connect(registry.db_path) as connection:
        search = VaultSearch(connection)
        await search.ensure_schema()
        await search.index_file(tiro, vault)
        await search.index_file(ai, vault)
        await connection.commit()

    rows = search_knowledge(registry, "정치 제품", limit=5)
    packet = prepare_socratic(registry, "정치 제품", limit=5)

    assert {row["source_trust"] for row in rows} == {
        "attributed_record",
        "ai_generated_unverified",
    }
    assert packet["preparation_complete"] is True
    assert packet["ready_to_use"]["opening_turn"].endswith(
        "이 개념을 초등학생에게 설명한다면 어떻게 말하시겠어요?"
    )
    assert packet["ready_to_use"]["grounded_claim"].startswith(
        "Tiro 전사에서 화자 미상 참석자가"
    )
    assert packet["excluded_from_factual_evidence"][0]["source_trust"] == (
        "ai_generated_unverified"
    )


def test_wiki_group_exposes_required_commands(vault: Path, tmp_path: Path) -> None:
    settings = Settings()
    settings.vault.root = vault
    settings.state.dir = tmp_path
    settings.state.db_file = "commands.db"

    with patch("onlime.wiki.commands.get_settings", return_value=settings):
        result = CliRunner().invoke(wiki, ["--max-file-bytes", "2000", "--help"])

    assert result.exit_code == 0
    for command in (
        "status",
        "scan",
        "pending",
        "preflight",
        "search",
        "evidence",
        "prepare",
        "mark",
    ):
        assert command in result.output


def test_preflight_command_emits_ready_false_and_nonzero(vault: Path, tmp_path: Path) -> None:
    settings = Settings()
    settings.vault.root = vault
    settings.state.dir = tmp_path
    settings.state.db_file = "commands.db"
    source = vault / "1.INPUT/Article/source.md"
    source.write_text("# Source\n", encoding="utf-8")

    with patch("onlime.wiki.commands.get_settings", return_value=settings):
        result = CliRunner().invoke(
            wiki,
            ["--max-file-bytes", "2000", "preflight"],
        )

    assert result.exit_code == 2
    payload = json.loads(result.output)
    assert payload["ready"] is False
    assert payload["read_only"] is True
