"""Bounded, provenance-aware evidence extraction from the local vault."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Sequence

from onlime.wiki.redaction import redact_text
from onlime.wiki.registry import KnowledgeRegistry, KnowledgeRegistryError
from onlime.wiki.trust import SourceTrust, classify_source_trust, parse_frontmatter

_TOKEN_RE = re.compile(r"[0-9A-Za-z가-힣_]+")
_TRANSCRIPT_HEADING_RE = re.compile(r"^##\s+(대화 전문|전사|Transcript)\s*$", re.I)
_AI_SUMMARY_HEADING_RE = re.compile(r"^##\s+(?:Tiro\s+)?(?:AI\s+)?요약\s*$", re.I)


def _allowed_roots(registry: KnowledgeRegistry) -> list[Path]:
    return [
        registry._resolve(root)  # noqa: SLF001 - same package safety boundary
        for root in (*registry.input_roots, *registry.output_roots)
    ]


def _is_allowed(registry: KnowledgeRegistry, path: Path) -> bool:
    return any(path.is_relative_to(root) for root in _allowed_roots(registry))


def resolve_evidence_path(registry: KnowledgeRegistry, source: str) -> Path:
    """Resolve a relative path or wikilink and reject ambiguity/outside paths."""

    value = source.strip().strip("`")
    if value.startswith("path="):
        value = value.split("=", 1)[1].strip().strip("`")
    link = re.fullmatch(r"\[\[([^\]]+)\]\]", value)
    if link:
        value = link.group(1).split("|", 1)[0].split("#", 1)[0].strip()
    value_path = Path(value)
    if value_path.is_absolute() or ".." in value_path.parts:
        candidate = registry._resolve(value_path)  # noqa: SLF001
        if (
            candidate.is_file()
            and candidate.suffix.casefold() == ".md"
            and _is_allowed(registry, candidate)
        ):
            return candidate
        raise KnowledgeRegistryError("Evidence path is not an allowed Markdown file")

    candidates: list[Path] = []
    direct_values = [value]
    if not value.casefold().endswith(".md"):
        direct_values.append(f"{value}.md")
    for direct in direct_values:
        try:
            candidate = registry._resolve(direct)  # noqa: SLF001
        except KnowledgeRegistryError:
            continue
        if candidate.is_file() and candidate.suffix.casefold() == ".md":
            candidates.append(candidate)
    if not candidates:
        stem = Path(value).stem
        for root in _allowed_roots(registry):
            if not root.exists():
                continue
            candidates.extend(
                path.resolve()
                for path in root.rglob("*.md")
                if path.is_file() and path.stem == stem
            )
    unique = sorted(set(candidates))
    if len(unique) > 1:
        raise KnowledgeRegistryError(f"Ambiguous evidence path: {source}")
    if not unique:
        raise KnowledgeRegistryError(f"Evidence path does not exist: {source}")
    path = unique[0]
    if not _is_allowed(registry, path):
        raise KnowledgeRegistryError("Evidence path is outside configured input/output roots")
    return path


def _section_for_line(
    line_index: int,
    transcript_start: int | None,
    ai_summary_start: int | None,
) -> str:
    if transcript_start is not None and line_index > transcript_start:
        return "transcript"
    if ai_summary_start is not None and line_index > ai_summary_start:
        return "ai_summary"
    return "editorial_summary"


def bounded_evidence(
    registry: KnowledgeRegistry,
    source: str,
    query: str,
    *,
    context_lines: int = 5,
    max_chars: int = 8_000,
    max_matches: int = 3,
) -> dict[str, Any]:
    """Return redacted, line-numbered windows without exposing a full note."""

    if not 0 <= context_lines <= 12:
        raise KnowledgeRegistryError("context_lines must be 0..12")
    if not 500 <= max_chars <= 8_192:
        raise KnowledgeRegistryError("max_chars must be 500..8192")
    if not 1 <= max_matches <= 5:
        raise KnowledgeRegistryError("max_matches must be 1..5")
    tokens = [token.casefold() for token in _TOKEN_RE.findall(query)[:12]]
    if not tokens:
        raise KnowledgeRegistryError("Evidence query has no searchable characters")

    path = resolve_evidence_path(registry, source)
    stat = path.stat()
    if stat.st_size > registry.max_file_bytes:
        raise KnowledgeRegistryError(
            f"Evidence source is quarantined as oversized ({stat.st_size} bytes)"
        )
    relative = registry._relative(path)  # noqa: SLF001
    raw_text = path.read_text(encoding="utf-8", errors="replace")
    trust = classify_source_trust(relative, raw_text)
    if trust.source_trust in {SourceTrust.AI_GENERATED, SourceTrust.VIRTUAL}:
        raise KnowledgeRegistryError(
            f"{trust.source_trust.value} cannot be used as factual evidence"
        )

    clean = redact_text(raw_text, relative_path=relative)
    lines = clean.splitlines()
    transcript_start = next(
        (index for index, line in enumerate(lines) if _TRANSCRIPT_HEADING_RE.match(line.strip())),
        None,
    )
    ai_summary_start = next(
        (index for index, line in enumerate(lines) if _AI_SUMMARY_HEADING_RE.match(line.strip())),
        None,
    )

    candidates: list[tuple[int, int, int]] = []
    for index, line in enumerate(lines):
        folded = line.casefold()
        hits = sum(token in folded for token in tokens)
        if hits:
            occurrences = sum(folded.count(token) for token in tokens)
            candidates.append((hits, occurrences, index))
    candidates.sort(key=lambda row: (-row[0], -row[1], row[2]))
    selected = sorted({row[2] for row in candidates[:max_matches]})

    windows: list[tuple[int, int]] = []
    for index in selected:
        start = max(0, index - context_lines)
        end = min(len(lines), index + context_lines + 1)
        if windows and start <= windows[-1][1]:
            windows[-1] = (windows[-1][0], max(windows[-1][1], end))
        else:
            windows.append((start, end))

    remaining = max_chars
    excerpts: list[dict[str, Any]] = []
    for start, end in windows:
        rendered: list[str] = []
        for index in range(start, end):
            line = lines[index]
            if len(line) > 1_200:
                positions = [
                    line.casefold().find(token)
                    for token in tokens
                    if token in line.casefold()
                ]
                center = min(positions) if positions else 0
                clip_start = max(0, center - 500)
                clip_end = min(len(line), clip_start + 1_200)
                line = (
                    ("… " if clip_start else "")
                    + line[clip_start:clip_end]
                    + (" …" if clip_end < len(line) else "")
                )
            rendered.append(f"{index + 1:>6}: {line}")
        excerpt = "\n".join(rendered)
        if len(excerpt) > remaining:
            excerpt = excerpt[: max(0, remaining - 16)].rstrip() + "\n… [TRUNCATED]"
        if excerpt:
            match_line = next(
                (index for index in selected if start <= index < end),
                start,
            )
            excerpts.append(
                {
                    "lines": f"{start + 1}-{end}",
                    "section": _section_for_line(match_line, transcript_start, ai_summary_start),
                    "text": excerpt,
                }
            )
            remaining -= len(excerpt)
        if remaining <= 16:
            break

    grounded_claim = None
    if trust.source_trust == SourceTrust.ATTRIBUTED_RECORD and transcript_start is not None:
        transcript_candidates = [
            row[2] for row in candidates if row[2] > transcript_start
        ]
        if transcript_candidates:
            claim = lines[transcript_candidates[0]].strip()
            if len(claim) > 600:
                claim = claim[:597].rstrip() + "…"
            grounded_claim = f'Tiro 전사에서 화자 미상 참석자가 "{claim}"라고 말했다.'

    metadata = parse_frontmatter(raw_text)
    people = metadata.get("attendees") or metadata.get("people") or []
    if not isinstance(people, Sequence) or isinstance(people, str):
        people = [people] if people else []
    return {
        "path": redact_text(relative),
        "title": redact_text(str(metadata.get("title") or path.stem)),
        "source_trust": trust.source_trust.value,
        "trust_note": trust.trust_note,
        "factual_use": (
            trust.source_trust == SourceTrust.ATTRIBUTED_RECORD
            and any(item["section"] == "transcript" for item in excerpts)
        ),
        "recorded_people": sorted(
            {redact_text(str(person).strip()) for person in people if str(person).strip()}
        ),
        "required_attribution_prefix": (
            "Tiro 전사에서 화자 미상 참석자가"
            if trust.source_trust == SourceTrust.ATTRIBUTED_RECORD
            else None
        ),
        "grounded_claim": grounded_claim,
        "query": redact_text(query),
        "matches": len(selected),
        "max_chars": max_chars,
        "excerpts": excerpts,
    }
