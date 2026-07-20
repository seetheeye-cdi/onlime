"""Click command group for the unified Onlime knowledge registry."""

from __future__ import annotations

import json
from functools import wraps
from pathlib import Path
from typing import Any, Callable, TypeVar, cast

import click

from onlime.config import get_settings
from onlime.wiki.evidence import bounded_evidence
from onlime.wiki.preflight import run_preflight
from onlime.wiki.prepare import prepare_socratic
from onlime.wiki.registry import KnowledgeRegistry, KnowledgeRegistryError
from onlime.wiki.search import search_knowledge

_F = TypeVar("_F", bound=Callable[..., Any])


def _emit(payload: Any) -> None:
    click.echo(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _safe_command(function: _F) -> _F:
    @wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return function(*args, **kwargs)
        except (KnowledgeRegistryError, OSError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc

    return cast(_F, wrapper)


@click.group()
@click.option(
    "--vault",
    "vault_root",
    type=click.Path(path_type=Path, file_okay=False),
    default=None,
    help="Override the configured Obsidian vault root.",
)
@click.option(
    "--db",
    "db_path",
    type=click.Path(path_type=Path, dir_okay=False),
    default=None,
    help="Override the configured Onlime SQLite database.",
)
@click.option(
    "--max-file-bytes",
    type=click.IntRange(min=1),
    default=1_000_000,
    show_default=True,
    help="Quarantine Markdown larger than this size.",
)
@click.pass_context
def wiki(
    context: click.Context,
    vault_root: Path | None,
    db_path: Path | None,
    max_file_bytes: int,
) -> None:
    """Inspect and operate the provenance-aware LLM Wiki registry."""

    settings = get_settings()
    context.obj = KnowledgeRegistry(
        db_path or settings.state.db_path,
        vault_root or settings.vault.root,
        max_file_bytes=max_file_bytes,
    )


@wiki.command("status")
@click.pass_obj
@_safe_command
def wiki_status(registry: KnowledgeRegistry) -> None:
    """Show registry, search index, and last-run state."""

    _emit(registry.status())


@wiki.command("scan")
@click.option(
    "--baseline",
    is_flag=True,
    help="Treat all currently unseen files as historical backlog.",
)
@click.pass_obj
@_safe_command
def wiki_scan(registry: KnowledgeRegistry, baseline: bool) -> None:
    """Hash configured input/output Markdown and update the registry only."""

    _emit(registry.scan(baseline=baseline))


@wiki.command("pending")
@click.option(
    "--status",
    "status_value",
    default="new,changed,backlog",
    show_default=True,
    help="Comma-separated registry statuses.",
)
@click.option("--limit", type=click.IntRange(1, 1000), default=25, show_default=True)
@click.pass_obj
@_safe_command
def wiki_pending(
    registry: KnowledgeRegistry,
    status_value: str,
    limit: int,
) -> None:
    """List the deterministic review queue."""

    statuses = tuple(value.strip() for value in status_value.split(",") if value.strip())
    _emit(registry.pending(statuses=statuses, limit=limit))


@wiki.command("preflight")
@click.pass_obj
@_safe_command
def wiki_preflight(registry: KnowledgeRegistry) -> None:
    """Run a read-only parity, duplicate, YAML, size, and privacy audit."""

    report = run_preflight(registry)
    _emit(report)
    if not report["ready"]:
        raise click.exceptions.Exit(2)


@wiki.command("search")
@click.argument("query")
@click.option(
    "--scope",
    type=click.Choice(["all", "input", "output", "wiki"]),
    default="all",
    show_default=True,
)
@click.option("--limit", type=click.IntRange(1, 100), default=10, show_default=True)
@click.pass_obj
@_safe_command
def wiki_search(
    registry: KnowledgeRegistry,
    query: str,
    scope: str,
    limit: int,
) -> None:
    """Search the shared redacted Onlime FTS index."""

    _emit(search_knowledge(registry, query, scope=scope, limit=limit))


@wiki.command("evidence")
@click.argument("source")
@click.argument("query")
@click.option("--context-lines", type=click.IntRange(0, 12), default=5, show_default=True)
@click.option("--max-chars", type=click.IntRange(500, 8192), default=8000, show_default=True)
@click.option("--max-matches", type=click.IntRange(1, 5), default=3, show_default=True)
@click.pass_obj
@_safe_command
def wiki_evidence(
    registry: KnowledgeRegistry,
    source: str,
    query: str,
    context_lines: int,
    max_chars: int,
    max_matches: int,
) -> None:
    """Return bounded, line-numbered evidence from one trusted-enough note."""

    _emit(
        bounded_evidence(
            registry,
            source,
            query,
            context_lines=context_lines,
            max_chars=max_chars,
            max_matches=max_matches,
        )
    )


@wiki.command("prepare")
@click.argument("topic")
@click.option("--limit", type=click.IntRange(1, 10), default=8, show_default=True)
@click.option("--max-docs", type=click.IntRange(1, 3), default=3, show_default=True)
@click.option(
    "--max-chars-per-doc",
    type=click.IntRange(1000, 8000),
    default=4000,
    show_default=True,
)
@click.pass_obj
@_safe_command
def wiki_prepare(
    registry: KnowledgeRegistry,
    topic: str,
    limit: int,
    max_docs: int,
    max_chars_per_doc: int,
) -> None:
    """Compile a one-shot Wiki-grounded Socratic preparation packet."""

    _emit(
        prepare_socratic(
            registry,
            topic,
            limit=limit,
            max_docs=max_docs,
            max_chars_per_doc=max_chars_per_doc,
        )
    )


@wiki.command("mark")
@click.argument("source")
@click.option(
    "--page",
    "wiki_pages",
    multiple=True,
    required=True,
    help="Existing page under 2.OUTPUT/Wiki; repeat for multiple pages.",
)
@click.pass_obj
@_safe_command
def wiki_mark(
    registry: KnowledgeRegistry,
    source: str,
    wiki_pages: tuple[str, ...],
) -> None:
    """Mark an unchanged source processed after validating its Wiki outputs."""

    _emit(registry.mark_processed(source, wiki_pages))
