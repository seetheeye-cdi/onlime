"""Consistent daily snapshots of the live Onlime SQLite state database."""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import structlog

from onlime.config import get_settings
from onlime.maintenance.base import BackgroundTask

logger = structlog.get_logger()


class DBBackupError(RuntimeError):
    """Raised when a database snapshot fails its integrity check."""


@dataclass(frozen=True, slots=True)
class DBBackupResult:
    path: Path
    created: bool
    removed: tuple[Path, ...] = ()


def _read_only_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro"


def _check_integrity(path: Path) -> None:
    # Snapshots are immutable while they are being verified. The immutable URI
    # prevents SQLite from creating ``-wal``/``-shm`` sidecars in a synced
    # backup directory.
    uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            row = connection.execute("PRAGMA integrity_check").fetchone()
    except sqlite3.DatabaseError as exc:
        raise DBBackupError(f"SQLite integrity check failed for {path}: {exc}") from exc
    if row != ("ok",):
        detail = row[0] if row else "no result"
        raise DBBackupError(f"SQLite integrity check failed for {path}: {detail}")


def _snapshot_path(source_db: Path, backup_dir: Path, snapshot_date: date) -> Path:
    suffix = source_db.suffix or ".db"
    return backup_dir / f"{source_db.stem}-{snapshot_date.isoformat()}{suffix}"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _same_snapshot(first: Path, second: Path) -> bool:
    return first.stat().st_size == second.stat().st_size and _sha256(first) == _sha256(second)


def _remove_sidecars(path: Path) -> None:
    """Remove journals that must never accompany a static snapshot."""

    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def _prune_expired_snapshots(
    *,
    source_db: Path,
    backup_dir: Path,
    snapshot_date: date,
    retention_days: int,
) -> tuple[Path, ...]:
    if retention_days < 1:
        raise ValueError("retention_days must be at least 1")

    suffix = source_db.suffix or ".db"
    prefix = f"{source_db.stem}-"
    cutoff = snapshot_date - timedelta(days=retention_days - 1)
    removed: list[Path] = []

    # Static snapshots never need journals. Remove legacy or orphaned sidecars
    # even when an older implementation already deleted their base database.
    for sidecar_suffix in ("-wal", "-shm", "-journal"):
        for sidecar in backup_dir.glob(
            f"{source_db.stem}-*{suffix}{sidecar_suffix}"
        ):
            sidecar.unlink(missing_ok=True)
        for sidecar in backup_dir.glob(
            f".{source_db.stem}-*{suffix}.*.tmp{sidecar_suffix}"
        ):
            sidecar.unlink(missing_ok=True)

    for candidate in backup_dir.glob(f"{source_db.stem}-*{suffix}"):
        date_text = candidate.name[len(prefix) : -len(suffix)]
        try:
            candidate_date = date.fromisoformat(date_text)
        except ValueError:
            continue
        if candidate_date < cutoff:
            _remove_sidecars(candidate)
            candidate.unlink()
            removed.append(candidate)

    return tuple(sorted(removed))


def create_daily_backup(
    source_db: Path,
    backup_dir: Path,
    *,
    retention_days: int = 30,
    snapshot_date: date | None = None,
) -> DBBackupResult:
    """Create one verified snapshot per calendar day.

    SQLite's online backup API reads a transactionally consistent view of a
    live WAL database. The verified temporary database is atomically renamed
    only after the copy and integrity check both succeed.
    """
    source_db = source_db.expanduser()
    backup_dir = backup_dir.expanduser()
    today = snapshot_date or date.today()

    if not source_db.is_file():
        raise FileNotFoundError(f"Onlime state database not found: {source_db}")
    if retention_days < 1:
        raise ValueError("retention_days must be at least 1")

    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = _snapshot_path(source_db, backup_dir, today)

    if target.exists():
        _check_integrity(target)
        _remove_sidecars(target)
        target.chmod(0o600)
        removed = _prune_expired_snapshots(
            source_db=source_db,
            backup_dir=backup_dir,
            snapshot_date=today,
            retention_days=retention_days,
        )
        return DBBackupResult(path=target, created=False, removed=removed)

    temp_file = tempfile.NamedTemporaryFile(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=backup_dir,
        delete=False,
    )
    temp_path = Path(temp_file.name)
    temp_file.close()

    try:
        with (
            closing(sqlite3.connect(_read_only_uri(source_db), uri=True)) as source,
            closing(sqlite3.connect(temp_path)) as destination,
        ):
            source.backup(destination)
            destination.commit()
            # The online backup can copy the source's persistent WAL journal
            # flag. Convert the static snapshot back to a single-file database
            # before publishing it into a sync folder.
            journal_mode = destination.execute("PRAGMA journal_mode=DELETE").fetchone()
            if journal_mode is None or str(journal_mode[0]).casefold() != "delete":
                raise DBBackupError(
                    f"Could not normalize snapshot journal mode for {temp_path}"
                )
        _check_integrity(temp_path)
        temp_path.chmod(0o600)

        with temp_path.open("rb") as snapshot:
            os.fsync(snapshot.fileno())
        os.replace(temp_path, target)
        _remove_sidecars(target)
        target.chmod(0o600)

        removed = _prune_expired_snapshots(
            source_db=source_db,
            backup_dir=backup_dir,
            snapshot_date=today,
            retention_days=retention_days,
        )
        logger.info(
            "db_backup.created",
            source=str(source_db),
            path=str(target),
            removed=len(removed),
        )
        return DBBackupResult(path=target, created=True, removed=removed)
    finally:
        _remove_sidecars(temp_path)
        temp_path.unlink(missing_ok=True)


def mirror_verified_backup(
    source_snapshot: Path,
    source_db: Path,
    mirror_dir: Path,
    *,
    retention_days: int = 30,
    snapshot_date: date | None = None,
) -> DBBackupResult:
    """Atomically copy a verified vault snapshot to a private sync directory."""
    source_snapshot = source_snapshot.expanduser()
    source_db = source_db.expanduser()
    mirror_dir = mirror_dir.expanduser()
    today = snapshot_date or date.today()

    if not source_snapshot.is_file():
        raise FileNotFoundError(f"Verified source snapshot not found: {source_snapshot}")
    if retention_days < 1:
        raise ValueError("retention_days must be at least 1")

    _check_integrity(source_snapshot)
    mirror_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = _snapshot_path(source_db, mirror_dir, today)

    if target.exists():
        try:
            _check_integrity(target)
            current = _same_snapshot(source_snapshot, target)
        except (DBBackupError, OSError):
            current = False
        if current:
            _remove_sidecars(target)
            target.chmod(0o600)
            removed = _prune_expired_snapshots(
                source_db=source_db,
                backup_dir=mirror_dir,
                snapshot_date=today,
                retention_days=retention_days,
            )
            return DBBackupResult(path=target, created=False, removed=removed)

    temp_file = tempfile.NamedTemporaryFile(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=mirror_dir,
        delete=False,
    )
    temp_path = Path(temp_file.name)
    temp_file.close()

    try:
        with (
            source_snapshot.open("rb") as source,
            temp_path.open("wb") as destination,
        ):
            shutil.copyfileobj(source, destination, length=1024 * 1024)
            destination.flush()
            os.fsync(destination.fileno())
        _check_integrity(temp_path)
        temp_path.chmod(0o600)
        os.replace(temp_path, target)
        _remove_sidecars(target)
        target.chmod(0o600)

        removed = _prune_expired_snapshots(
            source_db=source_db,
            backup_dir=mirror_dir,
            snapshot_date=today,
            retention_days=retention_days,
        )
        logger.info(
            "db_backup.mirrored",
            source=str(source_snapshot),
            path=str(target),
            removed=len(removed),
        )
        return DBBackupResult(path=target, created=True, removed=removed)
    finally:
        _remove_sidecars(temp_path)
        temp_path.unlink(missing_ok=True)


def create_daily_backup_set(
    source_db: Path,
    vault_backup_dir: Path,
    *,
    mirror_dir: Path | None = None,
    retention_days: int = 30,
    snapshot_date: date | None = None,
) -> tuple[DBBackupResult, ...]:
    """Create the vault snapshot and, when configured, its private cloud mirror."""
    primary = create_daily_backup(
        source_db,
        vault_backup_dir,
        retention_days=retention_days,
        snapshot_date=snapshot_date,
    )
    results = [primary]

    if mirror_dir is not None:
        resolved_primary = primary.path.parent.resolve()
        resolved_mirror = mirror_dir.expanduser().resolve()
        if resolved_mirror != resolved_primary:
            results.append(
                mirror_verified_backup(
                    primary.path,
                    source_db,
                    mirror_dir,
                    retention_days=retention_days,
                    snapshot_date=snapshot_date,
                )
            )

    return tuple(results)


class DBBackupTask(BackgroundTask):
    """Check hourly for today's missing database snapshot."""

    name = "db_backup"

    def __init__(self, interval_seconds: int = 3600) -> None:
        super().__init__(interval_seconds)

    async def run_once(self) -> None:
        settings = get_settings()
        results = await asyncio.to_thread(
            create_daily_backup_set,
            settings.state.db_path,
            settings.state.resolve_backup_dir(settings.vault.root),
            mirror_dir=settings.state.resolve_backup_mirror_dir(),
            retention_days=settings.state.backup_retention_days,
        )
        for result in results:
            if not result.created:
                logger.debug("db_backup.already_exists", path=str(result.path))
