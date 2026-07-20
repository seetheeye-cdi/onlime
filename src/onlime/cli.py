"""CLI entry point for Onlime."""

from __future__ import annotations

import asyncio
import os
import signal
import sqlite3
import sys
from pathlib import Path
from typing import Any

import click

from onlime import setup_logging
from onlime.config import Settings, get_settings
from onlime.wiki.commands import wiki as wiki_group

_RUNTIME_PROFILE_FULL = "full"
_RUNTIME_PROFILE_LAPTOP_KAKAO = "laptop_kakao"
_RUNTIME_PROFILE_MACMINI_CORE = "macmini_core"
_VALID_RUNTIME_PROFILES = {
    _RUNTIME_PROFILE_FULL,
    _RUNTIME_PROFILE_LAPTOP_KAKAO,
    _RUNTIME_PROFILE_MACMINI_CORE,
}


def _normalize_runtime_profile(profile: str) -> str:
    normalized = profile.strip().lower().replace("-", "_") if profile else _RUNTIME_PROFILE_FULL
    if not normalized:
        normalized = _RUNTIME_PROFILE_FULL
    if normalized not in _VALID_RUNTIME_PROFILES:
        raise ValueError(f"Unknown runtime profile: {profile}")
    return normalized


def _profile_pid_file(settings: Settings) -> Path:
    profile = _normalize_runtime_profile(settings.runtime.profile)
    name = "onlime.pid" if profile == _RUNTIME_PROFILE_FULL else f"onlime-{profile}.pid"
    return settings.state.dir.expanduser() / name


def _profile_allows_task(profile: str, task_key: str) -> bool:
    profile = _normalize_runtime_profile(profile)
    if profile == _RUNTIME_PROFILE_FULL:
        return True
    if profile == _RUNTIME_PROFILE_LAPTOP_KAKAO:
        return False
    return task_key != "kakao_sync"


def _profile_allows_connector(profile: str, connector_key: str) -> bool:
    profile = _normalize_runtime_profile(profile)
    if profile == _RUNTIME_PROFILE_FULL:
        return True
    if profile == _RUNTIME_PROFILE_LAPTOP_KAKAO:
        return False
    return connector_key != "kakao_txt_watcher"


def _profile_enables_remote_ingest_server(profile: str) -> bool:
    profile = _normalize_runtime_profile(profile)
    return profile in {_RUNTIME_PROFILE_FULL, _RUNTIME_PROFILE_MACMINI_CORE}


def _profile_needs_assistant_stack(profile: str) -> bool:
    profile = _normalize_runtime_profile(profile)
    return profile != _RUNTIME_PROFILE_LAPTOP_KAKAO


def _profile_runs_engine(profile: str) -> bool:
    profile = _normalize_runtime_profile(profile)
    return profile != _RUNTIME_PROFILE_LAPTOP_KAKAO


async def _run_kakao_collector(settings: Settings) -> None:
    import structlog

    from onlime.connectors.kakao import KakaoConnector
    from onlime.remote_ingest import RemoteIngestSink
    from onlime.security.secrets import get_secret_or_env

    logger = structlog.get_logger()

    if not settings.remote_ingest.enabled:
        raise RuntimeError("laptop_kakao profile requires remote_ingest.enabled=true")

    ingest_api_key = get_secret_or_env("onlime-ingest-api-key", "ONLIME_INGEST_API_KEY")
    sink = RemoteIngestSink(
        endpoint_url=settings.remote_ingest.endpoint_url,
        spool_dir=Path(settings.remote_ingest.spool_dir).expanduser(),
        request_timeout_seconds=settings.remote_ingest.request_timeout_seconds,
        api_key=ingest_api_key,
    )
    logger.info(
        "remote_ingest.forwarder_enabled",
        endpoint=settings.remote_ingest.endpoint_url,
        spool_dir=str(Path(settings.remote_ingest.spool_dir).expanduser()),
    )

    connectors: list[Any] = []

    async def _replay_loop() -> None:
        while True:
            await sink.replay_pending_once(limit=200)
            await asyncio.sleep(60)

    replay_task = asyncio.create_task(_replay_loop())

    if settings.kakao.enabled:
        kakao_conn = KakaoConnector()
        kakao_conn.set_remote_sink(sink)
        await kakao_conn.start(asyncio.Queue())
        connectors.append(kakao_conn)
        click.echo("KakaoTalk collector started.")

    await sink.replay_pending_once(limit=200)
    click.echo("Onlime Kakao collector running. Press Ctrl+C to stop.")

    shutdown_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, shutdown_event.set)

    await shutdown_event.wait()

    click.echo("\nShutting down...")
    for conn in reversed(connectors):
        await conn.stop()
    replay_task.cancel()
    try:
        await replay_task
    except asyncio.CancelledError:
        pass
    click.echo("Onlime Kakao collector stopped.")


def _acquire_pid_lock(settings: Settings) -> None:
    """Ensure only one daemon instance runs. Exit if another is alive."""
    pid_file = _profile_pid_file(settings)
    if pid_file.exists():
        try:
            old_pid = int(pid_file.read_text().strip())
            os.kill(old_pid, 0)
            click.echo(f"Onlime already running (PID {old_pid}). Exiting.")
            sys.exit(1)
        except (ProcessLookupError, ValueError):
            pass
        except PermissionError:
            click.echo("Onlime already running (PID, permission denied). Exiting.")
            sys.exit(1)
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(os.getpid()))


def _release_pid_lock(settings: Settings) -> None:
    """Remove PID file on shutdown."""
    pid_file = _profile_pid_file(settings)
    try:
        pid_file.unlink(missing_ok=True)
    except OSError:
        pass


@click.group()
def cli() -> None:
    """Onlime — Personal AI Second Brain."""
    setup_logging(get_settings().general.log_level)


cli.add_command(wiki_group)


@cli.command()
@click.option(
    "--profile",
    type=click.Choice(sorted(_VALID_RUNTIME_PROFILES), case_sensitive=False),
    default=None,
    help="Override runtime profile for this command.",
)
def status(profile: str | None) -> None:
    """Show system status."""
    settings = get_settings()
    if profile:
        settings.runtime.profile = profile
    db_path = settings.state.db_path

    click.echo("Onlime v2.0.0")
    click.echo(f"  Profile: {_normalize_runtime_profile(settings.runtime.profile)}")
    click.echo(f"  Vault:  {settings.vault.root}")
    click.echo(f"  DB:     {db_path} ({'exists' if db_path.exists() else 'not created'})")
    click.echo(f"  PID:    {_profile_pid_file(settings)}")
    click.echo(f"  Config: {settings.general.log_level} log level")


@cli.command("db-backup")
def db_backup() -> None:
    """Create today's verified vault snapshot and optional private mirror."""
    from onlime.maintenance.db_backup import DBBackupError, create_daily_backup_set

    settings = get_settings()
    backup_dir = settings.state.resolve_backup_dir(settings.vault.root)
    try:
        results = create_daily_backup_set(
            settings.state.db_path,
            backup_dir,
            mirror_dir=settings.state.resolve_backup_mirror_dir(),
            retention_days=settings.state.backup_retention_days,
        )
    except (DBBackupError, FileNotFoundError, OSError, sqlite3.Error, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc

    for index, result in enumerate(results):
        label = "" if index == 0 else "Mirror "
        action = "Created" if result.created else "Already current"
        click.echo(f"{label}{action}: {result.path}")
        if result.removed:
            click.echo(f"{label}expired snapshots removed: {len(result.removed)}")


@cli.command()
@click.option(
    "--profile",
    type=click.Choice(sorted(_VALID_RUNTIME_PROFILES), case_sensitive=False),
    default=None,
    help="Override runtime profile for this run.",
)
def run(profile: str | None) -> None:
    """Start the Onlime daemon."""
    settings = get_settings()
    if profile:
        settings.runtime.profile = profile
    _normalize_runtime_profile(settings.runtime.profile)
    _acquire_pid_lock(settings)
    try:
        asyncio.run(_run())
    finally:
        _release_pid_lock(settings)


async def _run() -> None:
    import structlog
    from onlime.engine import Engine
    from onlime.maintenance import (
        ClaudeSessionSync,
        DBBackupTask,
        EventRetryTask,
        GCalSyncTask,
        GraphIndexTask,
        KakaoSync,
        SchedulerTask,
        TelegramGroupDigestTask,
        VaultIndexTask,
        VaultJanitor,
    )
    from onlime.maintenance.db_checkpoint import DBCheckpointTask
    from onlime.maintenance.meeting_brief import MeetingBriefTask
    from onlime.search.fts import VaultSearch
    from onlime.security.secrets import get_secret_or_env
    from onlime.state.store import StateStore

    logger = structlog.get_logger()
    settings = get_settings()
    runtime_profile = _normalize_runtime_profile(settings.runtime.profile)
    logger.info("runtime.profile", profile=runtime_profile)

    if not _profile_runs_engine(runtime_profile):
        await _run_kakao_collector(settings)
        return

    store = StateStore(settings.state.db_path)
    await store.open()

    engine = Engine(store)
    await engine.start()
    event_queue = engine.queue

    ingest_server = None
    ingest_server_task = None
    if settings.remote_ingest.enabled and _profile_enables_remote_ingest_server(runtime_profile):
        import uvicorn
        from onlime.server.ingest import create_ingest_app
        ingest_api_key = get_secret_or_env("onlime-ingest-api-key", "ONLIME_INGEST_API_KEY")
        ingest_app = create_ingest_app(event_queue, api_key=ingest_api_key)
        ingest_config = uvicorn.Config(
            ingest_app,
            host=settings.remote_ingest.bind_host,
            port=settings.remote_ingest.port,
            log_level=settings.general.log_level.lower(),
        )
        ingest_server = uvicorn.Server(ingest_config)
        ingest_server_task = asyncio.create_task(ingest_server.serve())
        logger.info(
            "remote_ingest.server_enabled",
            host=settings.remote_ingest.bind_host,
            port=settings.remote_ingest.port,
        )

    vault_search = None
    semantic_search = None
    hybrid_search = None
    vault_graph = None
    if _profile_needs_assistant_stack(runtime_profile):
        vault_search = VaultSearch(store.db)
        await vault_search.ensure_schema()

        if settings.search.use_semantic:
            from onlime.search.semantic import SemanticSearch

            semantic_search = SemanticSearch()
            if await semantic_search.check_available():
                click.echo("Semantic search (Ollama) available.")
            else:
                click.echo("Semantic search unavailable (Ollama not running). FTS5 only.")
                semantic_search = None

        from onlime.search.graph import VaultGraph
        from onlime.search.hybrid import HybridSearch

        hybrid_search = HybridSearch(vault_search, semantic_search)
        vault_graph = VaultGraph(store.db, engine._name_index)
        await vault_graph.ensure_schema()

    personal_context_store = None
    if _profile_needs_assistant_stack(runtime_profile):
        from onlime.personal_context.store import PersonalContextStore

        pc_path = Path.home() / ".onlime" / "personal_context.yaml"
        personal_context_store = PersonalContextStore(pc_path)
        try:
            personal_context_store.load()
        except FileNotFoundError:
            logger.info("personal_context.no_file", path=str(pc_path))

    people_crm = None
    if settings.feature_flags.people_crm and _profile_needs_assistant_stack(runtime_profile):
        from onlime.processors.people_crm import PeopleCRM

        people_crm = PeopleCRM(store, engine._people_resolver, engine._name_index)
        engine.set_people_crm(people_crm)
        logger.info("people_crm.enabled")

    action_lifecycle = None
    if settings.feature_flags.action_lifecycle and _profile_needs_assistant_stack(runtime_profile):
        from onlime.processors.action_lifecycle import ActionLifecycle

        action_lifecycle = ActionLifecycle(store, engine._people_resolver)
        engine.set_action_lifecycle(action_lifecycle)
        logger.info("action_lifecycle.enabled")

    synthesizer = None
    if settings.feature_flags.synthesis and _profile_needs_assistant_stack(runtime_profile):
        from anthropic import AsyncAnthropic
        from onlime.processors.synthesizer import Synthesizer

        _claude_client = AsyncAnthropic(
            api_key=get_secret_or_env("claude-api-key", "ANTHROPIC_API_KEY")
        )
        synthesizer = Synthesizer(
            store=store,
            hybrid=hybrid_search,
            graph=vault_graph,
            name_index=engine._name_index,
            vault_root=settings.vault.root.expanduser(),
            claude_client=_claude_client,
        )
        logger.info("synthesizer.enabled")

    _claude_sync_task = ClaudeSessionSync(interval_seconds=900, db=store.db)
    _claude_sync_task.personal_context_store = personal_context_store

    _bg_tasks: list[tuple[str, str, object, bool]] = [
        (
            "vault_janitor",
            "Vault janitor (every 30 min)",
            VaultJanitor(interval_seconds=1800, name_index=engine._name_index),
            _profile_needs_assistant_stack(runtime_profile),
        ),
        (
            "kakao_sync",
            f"KakaoTalk sync (every {settings.kakao.poll_interval_minutes} min)",
            KakaoSync(interval_seconds=settings.kakao.poll_interval_minutes * 60),
            settings.kakao.enabled and settings.kakao.use_kakaocli,
        ),
        (
            "gcal_sync",
            "GCal sync (every {0} min)".format(settings.gcal.schedule_minutes),
            GCalSyncTask(interval_seconds=settings.gcal.schedule_minutes * 60),
            settings.gcal.enabled,
        ),
        (
            "vault_index",
            "Vault indexer (every 10 min, FTS5 + semantic)",
            VaultIndexTask(interval_seconds=600, search=vault_search, semantic=semantic_search),
            _profile_needs_assistant_stack(runtime_profile),
        ),
        (
            "graph_index",
            "Graph indexer (every 10 min, wikilinks)",
            GraphIndexTask(interval_seconds=600, graph=vault_graph),
            _profile_needs_assistant_stack(runtime_profile),
        ),
        (
            "claude_sync",
            "Claude session sync (every 15 min)",
            _claude_sync_task,
            _profile_needs_assistant_stack(runtime_profile),
        ),
        (
            "event_retry",
            "Event retry (every 5 min)",
            EventRetryTask(interval_seconds=300, engine_queue=event_queue),
            _profile_needs_assistant_stack(runtime_profile),
        ),
        (
            "scheduler",
            "Scheduler (brief/summary, every 5 min check)",
            SchedulerTask(interval_seconds=300),
            settings.scheduler.enabled and _profile_needs_assistant_stack(runtime_profile),
        ),
        (
            "meeting_brief",
            "Meeting brief (every 5 min check)",
            MeetingBriefTask(interval_seconds=300),
            settings.gcal.enabled and _profile_needs_assistant_stack(runtime_profile),
        ),
        (
            "db_checkpoint",
            "DB WAL checkpoint (every 1h)",
            DBCheckpointTask(interval_seconds=3600),
            True,
        ),
        (
            "db_backup",
            "DB backup (hourly check, one snapshot per day)",
            DBBackupTask(interval_seconds=3600),
            settings.state.backup_enabled,
        ),
        (
            "telegram_group_digest",
            "Telegram group digest (every {} min)".format(
                settings.telegram_bot.group_digest_interval_minutes
            ),
            TelegramGroupDigestTask(
                interval_seconds=settings.telegram_bot.group_digest_interval_minutes * 60,
                group_ids=settings.telegram_bot.allowed_group_ids,
            ),
            settings.telegram_bot.group_sync_enabled and _profile_needs_assistant_stack(runtime_profile),
        ),
    ]

    if settings.gdrive.enabled and settings.gdrive.watch_paths:
        from onlime.connectors.gdrive import GDriveRescanTask

        _bg_tasks.insert(
            2,
            (
                "gdrive_rescan",
                "GDrive rescan (every 30 min)",
                GDriveRescanTask(interval_seconds=1800, queue=event_queue),
                _profile_needs_assistant_stack(runtime_profile),
            ),
        )

    if settings.aside.enabled:
        from onlime.connectors.aside import AsideDigestTask

        _bg_tasks.append(
            (
                "aside_digest",
                "Aside digest (every {} min)".format(settings.aside.interval_minutes),
                AsideDigestTask(interval_seconds=settings.aside.interval_minutes * 60),
                _profile_needs_assistant_stack(runtime_profile),
            )
        )

    if settings.tiro.enabled:
        from onlime.connectors.tiro import TiroSyncTask

        _bg_tasks.append(
            (
                "tiro_sync",
                "Tiro sync (every {} min)".format(settings.tiro.interval_minutes),
                TiroSyncTask(
                    interval_seconds=settings.tiro.interval_minutes * 60,
                    queue=event_queue,
                ),
                _profile_needs_assistant_stack(runtime_profile),
            )
        )

    if settings.notion.enabled:
        from onlime.outputs.notion import NotionSyncTask

        _bg_tasks.append(
            (
                "notion_sync",
                "Notion sync (every {} min)".format(settings.notion.interval_minutes),
                NotionSyncTask(interval_seconds=settings.notion.interval_minutes * 60),
                _profile_needs_assistant_stack(runtime_profile),
            )
        )

    if settings.linear.enabled:
        from onlime.outputs.linear import LinearSyncTask

        _bg_tasks.append(
            (
                "linear_sync",
                "Linear sync (every {} min)".format(settings.linear.interval_minutes),
                LinearSyncTask(interval_seconds=settings.linear.interval_minutes * 60),
                _profile_needs_assistant_stack(runtime_profile),
            )
        )

    if settings.feature_flags.people_crm and people_crm is not None and _profile_needs_assistant_stack(runtime_profile):
        from onlime.maintenance.people_timeline_indexer import PeopleTimelineIndexerTask

        _bg_tasks.append(
            (
                "people_timeline_indexer",
                "People timeline indexer (every 30 min)",
                PeopleTimelineIndexerTask(
                    store=store,
                    crm=people_crm,
                    vault_root=settings.vault.root.expanduser(),
                ),
                True,
            )
        )

    if settings.feature_flags.action_lifecycle and action_lifecycle is not None and _profile_needs_assistant_stack(runtime_profile):
        from onlime.maintenance.action_escalator import ActionEscalatorTask

        _bg_tasks.append(
            (
                "action_escalator",
                "Action escalator (every 1h)",
                ActionEscalatorTask(
                    store=store,
                    lifecycle=action_lifecycle,
                    vault_root=settings.vault.root.expanduser(),
                    telegram_sender=None,
                ),
                True,
            )
        )

    tasks: list[Any] = []
    kakao_sync_running = False
    for task_key, label, task_obj, enabled in _bg_tasks:
        if not enabled or not _profile_allows_task(runtime_profile, task_key):
            continue
        try:
            await task_obj.start(store)
            tasks.append(task_obj)
            if task_key == "kakao_sync":
                kakao_sync_running = True
            click.echo(f"{label} started.")
        except Exception as exc:
            click.echo(f"{label} failed to start: {exc}")

    _conn_defs: list[tuple[str, str, str, str, bool]] = [
        ("telegram", "Telegram bot", "onlime.connectors.telegram", "TelegramConnector", settings.telegram_bot.enabled),
        ("gdrive", "GDrive watcher", "onlime.connectors.gdrive", "GDriveConnector", settings.gdrive.enabled and bool(settings.gdrive.watch_paths)),
        ("slack", "Slack connector", "onlime.connectors.slack", "SlackConnector", settings.slack.enabled),
    ]

    from onlime.security.log_sanitize import sanitize_exc

    async def _start_connector_with_retry(
        conn: Any,
        label: str,
        queue: asyncio.Queue[dict[str, Any]],
        attempts: int = 3,
    ) -> bool:
        """Try to start a connector with exponential backoff. Returns True on success."""
        delays = (2, 4, 8)
        for i in range(attempts):
            try:
                await conn.start(queue)
                return True
            except Exception as exc:
                logger.warning(
                    "connector.start_attempt_failed",
                    label=label,
                    attempt=i + 1,
                    error=sanitize_exc(exc),
                )
                if i < attempts - 1:
                    await asyncio.sleep(delays[i])
        return False

    shutdown_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, shutdown_event.set)

    from onlime.maintenance.connector_watchdog import ConnectorWatchdog
    watchdog = ConnectorWatchdog(interval_seconds=60, shutdown_event=shutdown_event)

    # Snapshot the tasks that accept dependency injection BEFORE the watchdog
    # is appended to `tasks`.  This prevents the closure from iterating over
    # the watchdog (which has none of the set_* methods) on every re-wire.
    _wireable_attr = (
        "set_telegram_app", "set_name_index", "set_vault_search",
        "set_vault_graph", "set_people_resolver",
    )
    _wireable_tasks: list[Any] = [
        t for t in tasks if any(hasattr(t, m) for m in _wireable_attr)
    ]

    async def _wire_telegram(conn: Any) -> None:
        """Apply ALL dependency injection for TelegramConnector.

        Called once after first start and re-run by the watchdog after every
        successful restart so the bot never operates with None attributes.
        """
        engine.set_telegram_app(conn._app)
        conn.set_vault_search(hybrid_search)
        conn.set_vault_graph(vault_graph)
        conn.set_store(store)
        conn.set_name_index(engine._name_index)
        conn.set_people_resolver(engine._people_resolver)
        conn.set_personal_context_store(personal_context_store)
        conn.set_people_crm(people_crm)
        conn.set_action_lifecycle(action_lifecycle)
        conn.set_synthesizer(synthesizer)
        for t in _wireable_tasks:
            if hasattr(t, "set_telegram_app"):
                t.set_telegram_app(conn._app)
            if hasattr(t, "set_name_index"):
                t.set_name_index(engine._name_index)
            if hasattr(t, "set_vault_search"):
                t.set_vault_search(hybrid_search)
            if hasattr(t, "set_vault_graph"):
                t.set_vault_graph(vault_graph)
            if hasattr(t, "set_people_resolver"):
                t.set_people_resolver(engine._people_resolver)
        _allowed = settings.telegram_bot.allowed_user_ids
        if _allowed and settings.feature_flags.action_lifecycle:
            _tg_chat_id = _allowed[0]
            _tg_app = conn._app

            async def _tg_send(text: str, *, _app: object = _tg_app, _cid: int = _tg_chat_id) -> None:
                await _app.bot.send_message(chat_id=_cid, text=text)  # type: ignore[union-attr]

            for t in tasks:
                if hasattr(t, "name") and getattr(t, "name", None) == "action_escalator":
                    t._tg = _tg_send

    connectors: list[Any] = []
    for conn_key, label, mod_path, cls_name, enabled in _conn_defs:
        if not enabled or not _profile_allows_connector(runtime_profile, conn_key):
            continue
        import importlib

        mod = importlib.import_module(mod_path)
        cls = getattr(mod, cls_name)
        conn = cls()
        started = await _start_connector_with_retry(conn, label, event_queue)
        connectors.append(conn)
        if cls_name == "TelegramConnector":
            watchdog.register(conn, label, event_queue, on_start=_wire_telegram)
            if started:
                await _wire_telegram(conn)
        else:
            watchdog.register(conn, label, event_queue)
        if started:
            click.echo(f"{label} started.")
        else:
            click.echo(f"{label} failed to start (watchdog will retry).")

    if (
        settings.kakao.enabled
        and settings.kakao.export_dir
        and not kakao_sync_running
        and _profile_allows_connector(runtime_profile, "kakao_txt_watcher")
    ):
        from onlime.connectors.kakao import KakaoConnector

        kakao_conn = KakaoConnector()
        started_kakao = await _start_connector_with_retry(kakao_conn, "KakaoTalk watcher", event_queue)
        connectors.append(kakao_conn)
        watchdog.register(kakao_conn, "KakaoTalk watcher", event_queue)
        if started_kakao:
            click.echo("KakaoTalk watcher started.")
        else:
            click.echo("KakaoTalk watcher failed to start (watchdog will retry).")

    await watchdog.start(store)
    tasks.append(watchdog)
    click.echo("Connector watchdog started.")

    click.echo("Onlime running. Press Ctrl+C to stop.")

    await shutdown_event.wait()

    click.echo("\nShutting down...")
    # Stop the watchdog first so it cannot race with the connector stop() calls
    # that follow.  BackgroundTask.stop() cancels and awaits the loop task, so
    # any in-flight run_once() (including restart()) is fully drained before we
    # proceed.
    await watchdog.stop()
    for conn in reversed(connectors):
        await conn.stop()
    # Stop the remaining background tasks (watchdog already stopped above).
    for t in reversed(tasks):
        if t is not watchdog:
            await t.stop()
    if ingest_server is not None:
        ingest_server.should_exit = True
    if ingest_server_task is not None:
        await ingest_server_task
    await engine.stop()
    await store.close()
    click.echo("Onlime stopped.")


@cli.command()
def setup() -> None:
    """Initialize config and data directories."""
    settings = get_settings()
    state_dir = settings.state.dir.expanduser()
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "logs").mkdir(exist_ok=True)

    vault_root = settings.vault.root.expanduser()
    if vault_root.exists():
        for subdir in [
            settings.vault.system_dir,
            settings.vault.inbox_dir,
            settings.vault.meeting_dir,
            settings.vault.article_dir,
            settings.vault.book_dir,
            settings.vault.class_dir,
            settings.vault.media_dir,
            settings.vault.term_dir,
            settings.vault.quote_dir,
            settings.vault.people_dir,
            settings.vault.recording_dir,
            settings.vault.input_archive_dir,
            settings.vault.daily_dir,
            settings.vault.weekly_dir,
            settings.vault.monthly_dir,
            settings.vault.project_dir,
            settings.vault.explore_dir,
            settings.vault.think_dir,
            settings.vault.questions_dir,
            settings.vault.output_people_dir,
            settings.vault.wiki_dir,
            settings.vault.archive_dir,
        ]:
            (vault_root / subdir).mkdir(parents=True, exist_ok=True)
        click.echo(f"Vault directories created in {vault_root}")
    else:
        click.echo(f"Vault root not found: {vault_root}")

    click.echo(f"Data directory: {state_dir}")
    click.echo("Setup complete.")
