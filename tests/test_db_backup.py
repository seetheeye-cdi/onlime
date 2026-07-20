from __future__ import annotations

import sqlite3
import stat
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

import onlime.cli as cli_module
import onlime.maintenance.db_backup as db_backup_module
from onlime.config import Settings, StateSettings, VaultSettings
from onlime.maintenance.db_backup import (
    DBBackupError,
    DBBackupTask,
    create_daily_backup,
    create_daily_backup_set,
)


def _create_live_database(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE facts (id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute("INSERT INTO facts(value) VALUES ('kept from WAL')")
    connection.commit()
    return connection


def _read_values(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as connection:
        return [row[0] for row in connection.execute("SELECT value FROM facts ORDER BY id")]


def test_backup_is_integral_private_and_includes_live_wal_data(tmp_path: Path) -> None:
    source_path = tmp_path / "state" / "onlime.db"
    source = _create_live_database(source_path)
    backup_dir = tmp_path / "vault" / "0.SYSTEM" / "LLM-Wiki" / "backups"
    try:
        result = create_daily_backup(
            source_path,
            backup_dir,
            snapshot_date=date(2026, 7, 20),
        )
    finally:
        source.close()

    assert result.created is True
    assert result.path == backup_dir / "onlime-2026-07-20.db"
    assert _read_values(result.path) == ["kept from WAL"]
    with closing(sqlite3.connect(result.path)) as backup:
        assert backup.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert backup.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    assert stat.S_IMODE(result.path.stat().st_mode) == 0o600
    assert not list(backup_dir.glob("*.tmp"))
    assert not list(backup_dir.glob("*.db-wal"))
    assert not list(backup_dir.glob("*.db-shm"))


def test_same_day_backup_is_idempotent(tmp_path: Path) -> None:
    source_path = tmp_path / "onlime.db"
    source = _create_live_database(source_path)
    backup_dir = tmp_path / "backups"
    try:
        first = create_daily_backup(
            source_path,
            backup_dir,
            snapshot_date=date(2026, 7, 20),
        )
        Path(f"{first.path}-wal").write_bytes(b"")
        Path(f"{first.path}-shm").write_bytes(b"stale")
        source.execute("INSERT INTO facts(value) VALUES ('later change')")
        source.commit()
        second = create_daily_backup(
            source_path,
            backup_dir,
            snapshot_date=date(2026, 7, 20),
        )
    finally:
        source.close()

    assert first.created is True
    assert second.created is False
    assert second.path == first.path
    assert _read_values(second.path) == ["kept from WAL"]
    assert list(backup_dir.glob("*.db")) == [first.path]
    assert not Path(f"{first.path}-wal").exists()
    assert not Path(f"{first.path}-shm").exists()


def test_retention_removes_only_expired_matching_snapshots(tmp_path: Path) -> None:
    source_path = tmp_path / "onlime.db"
    source = _create_live_database(source_path)
    backup_dir = tmp_path / "backups"
    unrelated = backup_dir / "manual-copy.db"
    expired_wal = backup_dir / "onlime-2026-07-15.db-wal"
    expired_shm = backup_dir / "onlime-2026-07-15.db-shm"
    orphan_temp_shm = backup_dir / ".onlime-2026-07-15.db.abc123.tmp-shm"
    try:
        for snapshot_date in (
            date(2026, 7, 15),
            date(2026, 7, 18),
            date(2026, 7, 19),
            date(2026, 7, 20),
        ):
            create_daily_backup(
                source_path,
                backup_dir,
                retention_days=3,
                snapshot_date=snapshot_date,
            )
        expired_wal.write_bytes(b"")
        expired_shm.write_bytes(b"stale")
        orphan_temp_shm.write_bytes(b"stale")
        create_daily_backup(
            source_path,
            backup_dir,
            retention_days=3,
            snapshot_date=date(2026, 7, 20),
        )
        unrelated.write_bytes(b"not managed by the daily backup")
    finally:
        source.close()

    assert sorted(path.name for path in backup_dir.glob("onlime-*.db")) == [
        "onlime-2026-07-18.db",
        "onlime-2026-07-19.db",
        "onlime-2026-07-20.db",
    ]
    assert unrelated.exists()
    assert not expired_wal.exists()
    assert not expired_shm.exists()
    assert not orphan_temp_shm.exists()


def test_integrity_failure_never_publishes_partial_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_path = tmp_path / "onlime.db"
    source = _create_live_database(source_path)
    backup_dir = tmp_path / "backups"

    def reject_snapshot(path: Path) -> None:
        raise DBBackupError(f"rejected {path}")

    monkeypatch.setattr(db_backup_module, "_check_integrity", reject_snapshot)
    try:
        with pytest.raises(DBBackupError):
            create_daily_backup(
                source_path,
                backup_dir,
                snapshot_date=date(2026, 7, 20),
            )
    finally:
        source.close()

    assert not (backup_dir / "onlime-2026-07-20.db").exists()
    assert list(backup_dir.iterdir()) == []


def test_backup_path_resolves_under_vault_and_rejects_escape(tmp_path: Path) -> None:
    mirror_dir = tmp_path / "Cloud" / "Onlime"
    state = StateSettings(
        backup_relative_path=Path("0.SYSTEM/Private DB"),
        backup_mirror_dir=mirror_dir,
    )
    assert state.resolve_backup_dir(tmp_path / "Vault") == tmp_path / "Vault" / "0.SYSTEM" / "Private DB"
    assert state.resolve_backup_mirror_dir() == mirror_dir

    with pytest.raises(ValidationError):
        StateSettings(backup_relative_path=Path("../outside"))
    with pytest.raises(ValidationError):
        StateSettings(backup_relative_path=tmp_path / "absolute")
    with pytest.raises(ValidationError):
        StateSettings(backup_mirror_dir=Path("relative/cloud"))


def test_backup_set_creates_byte_identical_private_mirror(tmp_path: Path) -> None:
    source_path = tmp_path / "state" / "onlime.db"
    source = _create_live_database(source_path)
    vault_dir = tmp_path / "Vault" / "0.SYSTEM" / "LLM-Wiki" / "backups"
    mirror_dir = tmp_path / "Cloud" / "Onlime"
    try:
        first = create_daily_backup_set(
            source_path,
            vault_dir,
            mirror_dir=mirror_dir,
            snapshot_date=date(2026, 7, 20),
        )
        second = create_daily_backup_set(
            source_path,
            vault_dir,
            mirror_dir=mirror_dir,
            snapshot_date=date(2026, 7, 20),
        )
    finally:
        source.close()

    assert len(first) == 2
    assert [result.created for result in first] == [True, True]
    assert [result.created for result in second] == [False, False]
    assert first[0].path.read_bytes() == first[1].path.read_bytes()
    assert first[1].path.parent == mirror_dir
    assert stat.S_IMODE(first[1].path.stat().st_mode) == 0o600
    with closing(sqlite3.connect(first[1].path)) as mirror:
        assert mirror.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_backup_set_repairs_valid_but_divergent_same_day_mirror(tmp_path: Path) -> None:
    source_path = tmp_path / "state" / "onlime.db"
    source = _create_live_database(source_path)
    vault_dir = tmp_path / "Vault" / "backups"
    mirror_dir = tmp_path / "Cloud" / "backups"
    try:
        first = create_daily_backup_set(
            source_path,
            vault_dir,
            mirror_dir=mirror_dir,
            snapshot_date=date(2026, 7, 20),
        )
        with closing(sqlite3.connect(first[1].path)) as divergent:
            divergent.execute("INSERT INTO facts(value) VALUES ('valid but divergent')")
            divergent.commit()
        assert first[0].path.read_bytes() != first[1].path.read_bytes()

        repaired = create_daily_backup_set(
            source_path,
            vault_dir,
            mirror_dir=mirror_dir,
            snapshot_date=date(2026, 7, 20),
        )
    finally:
        source.close()

    assert [result.created for result in repaired] == [False, True]
    assert repaired[0].path.read_bytes() == repaired[1].path.read_bytes()


def test_db_backup_command_uses_configured_vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source_path = tmp_path / "state" / "onlime.db"
    source = _create_live_database(source_path)
    settings = Settings(
        vault=VaultSettings(root=tmp_path / "Vault"),
        state=StateSettings(
            dir=source_path.parent,
            db_file=source_path.name,
            backup_relative_path=Path("0.SYSTEM/DB Backups"),
            backup_mirror_dir=tmp_path / "Cloud" / "DB Backups",
        ),
    )
    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)
    try:
        result = CliRunner().invoke(cli_module.cli, ["db-backup"])
    finally:
        source.close()

    expected_dir = tmp_path / "Vault" / "0.SYSTEM" / "DB Backups"
    assert result.exit_code == 0, result.output
    assert "Created:" in result.output
    assert "Mirror Created:" in result.output
    assert str(expected_dir) in result.output
    assert len(list(expected_dir.glob("onlime-*.db"))) == 1
    assert len(list((tmp_path / "Cloud" / "DB Backups").glob("onlime-*.db"))) == 1


@pytest.mark.asyncio
async def test_background_task_writes_to_configured_vault(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_path = tmp_path / "state" / "onlime.db"
    source = _create_live_database(source_path)
    settings = Settings(
        vault=VaultSettings(root=tmp_path / "Vault"),
        state=StateSettings(
            dir=source_path.parent,
            db_file=source_path.name,
            backup_mirror_dir=tmp_path / "Cloud" / "DB Backups",
        ),
    )
    monkeypatch.setattr(db_backup_module, "get_settings", lambda: settings)
    try:
        await DBBackupTask().run_once()
    finally:
        source.close()

    backup_dir = settings.state.resolve_backup_dir(settings.vault.root)
    assert len(list(backup_dir.glob("onlime-*.db"))) == 1
    mirror_dir = settings.state.resolve_backup_mirror_dir()
    assert mirror_dir is not None
    assert len(list(mirror_dir.glob("onlime-*.db"))) == 1
