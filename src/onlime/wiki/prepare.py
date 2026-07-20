"""One-shot preparation packet for Wiki-grounded Socratic dialogue."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from onlime.wiki.evidence import bounded_evidence
from onlime.wiki.redaction import redact_text
from onlime.wiki.registry import KnowledgeRegistry, KnowledgeRegistryError
from onlime.wiki.search import search_knowledge
from onlime.wiki.trust import SourceTrust


def prepare_socratic(
    registry: KnowledgeRegistry,
    topic: str,
    *,
    limit: int = 8,
    max_docs: int = 3,
    max_chars_per_doc: int = 4_000,
) -> dict[str, Any]:
    """Compile bounded context once; the dialogue should not rescan the vault."""

    if not 1 <= max_docs <= 3:
        raise ValueError("max_docs must be 1..3")
    if not 1_000 <= max_chars_per_doc <= 8_000:
        raise ValueError("max_chars_per_doc must be 1000..8000")
    rows = search_knowledge(
        registry,
        topic,
        scope="all",
        limit=limit,
        include_internal_path=True,
    )
    excluded_trust = {
        SourceTrust.AI_GENERATED.value,
        SourceTrust.VIRTUAL.value,
    }
    excluded = [
        {
            "path": row["path"],
            "title": row["title"],
            "source_trust": row["source_trust"],
            "reason": "미검증 AI·가상 자료는 사실 근거에서 제외",
        }
        for row in rows
        if row["source_trust"] in excluded_trust
    ]
    priority = {
        SourceTrust.ATTRIBUTED_RECORD.value: 0,
        SourceTrust.USER_PROVIDED.value: 1,
        SourceTrust.EXTERNAL_CAPTURE.value: 2,
        SourceTrust.WIKI_SYNTHESIS.value: 3,
        SourceTrust.RAW_UNCLASSIFIED.value: 4,
        SourceTrust.DERIVED_OUTPUT.value: 5,
    }
    candidates = [
        row
        for row in rows
        if row["source_trust"] not in excluded_trust
        and Path(str(row["_source_path"])).name
        not in {"index.md", "_index.md", "log.md", "lint-report.md"}
        and row["status"] != "quarantined"
    ]
    candidates.sort(key=lambda row: (priority.get(str(row["source_trust"]), 9), row["rank"]))

    evidence: list[dict[str, Any]] = []
    for row in candidates:
        if len(evidence) >= max_docs:
            break
        try:
            package = bounded_evidence(
                registry,
                str(row["_source_path"]),
                topic,
                context_lines=4,
                max_chars=max_chars_per_doc,
                max_matches=3,
            )
        except (KnowledgeRegistryError, OSError):
            continue
        evidence.append(package)

    grounded_claims = [
        str(item["grounded_claim"]) for item in evidence if item.get("grounded_claim")
    ]
    if grounded_claims:
        opening_context = grounded_claims[0]
    elif evidence:
        first = evidence[0]
        opening_context = (
            f"추론: [[{str(first['path']).removesuffix('.md')}]]가 관련 근거 후보로 검색됐지만 "
            f"{first['source_trust']}의 한계를 유지하겠습니다."
        )
    else:
        opening_context = "추론: 현재 준비 패킷에는 이 주제를 직접 뒷받침하는 검증 근거가 없습니다."
    opening_question = "이 개념을 초등학생에게 설명한다면 어떻게 말하시겠어요?"

    memory_path = registry.vault_root / "Memory.md"
    memory = ""
    if memory_path.is_file():
        memory = redact_text(
            memory_path.read_text(encoding="utf-8", errors="replace"),
            relative_path="Memory.md",
        )[:3_000]
    public_rows = [{key: value for key, value in row.items() if key != "_source_path"} for row in rows]
    return {
        "mode": "socratic_preparation",
        "topic": redact_text(topic),
        "preparation_complete": True,
        "response_contract": {
            "question_count": "정확히 1개",
            "first_turn": "ready_to_use.opening_turn을 그대로 사용한다.",
            "sentence_rule": "근거 문장은 grounded_claim을 복사하고 그 외 설명·사실 문장은 '추론:'으로 시작한다.",
            "tiro_attribution": "실명이 직접 연결되지 않으면 'Tiro 전사에서 화자 미상 참석자가'로 시작한다.",
            "write_policy": "첫 턴에는 파일을 쓰지 않는다. 사용자가 끝낼 때만 합의된 통찰을 Wiki에 제안한다.",
        },
        "ready_to_use": {
            "grounded_claim": grounded_claims[0] if grounded_claims else None,
            "opening_turn": f"{opening_context}\n\n{opening_question}",
        },
        "memory_context": memory,
        "context_results": public_rows,
        "selected_evidence": evidence,
        "excluded_from_factual_evidence": excluded,
    }
