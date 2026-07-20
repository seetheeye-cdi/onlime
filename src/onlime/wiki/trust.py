"""Source-provenance classification for vault documents."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any, Mapping

import yaml

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_AI_SOURCE_RE = re.compile(
    r"(?i)(chatgpt|claude(?:\s+(?:ai|code))?|gemini|copilot|perplexity|"
    r"\bgpt[-\s]?\d|\bo[134](?:[-\s]|$)|chatgpt\.com|claude\.ai|"
    r"gemini\.google\.com)"
)
_VIRTUAL_SOURCE_RE = re.compile(
    r"(?i)(가상\s*(?:사례|시나리오|예시|인물|기업)|"
    r"virtual\s+(?:case|scenario|example)|hypothetical)"
)


class SourceTrust(StrEnum):
    """Stable provenance labels stored in ``knowledge_sources``."""

    ATTRIBUTED_RECORD = "attributed_record"
    USER_PROVIDED = "user_provided_source"
    EXTERNAL_CAPTURE = "external_capture_unverified"
    RAW_UNCLASSIFIED = "raw_unclassified"
    AI_GENERATED = "ai_generated_unverified"
    VIRTUAL = "virtual_unverified"
    WIKI_SYNTHESIS = "wiki_synthesis"
    DERIVED_OUTPUT = "derived_output"


@dataclass(frozen=True, slots=True)
class TrustAssessment:
    """A provenance label and the operational limitation it implies."""

    source_trust: SourceTrust
    trust_note: str


def parse_frontmatter(text: str) -> dict[str, Any]:
    """Return YAML frontmatter as a mapping.

    Invalid YAML is intentionally treated as absent here. The preflight and
    registry scanner report the parsing error separately.
    """

    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}
    try:
        value = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return {}
    return value if isinstance(value, dict) else {}


def frontmatter_error(text: str) -> str | None:
    """Return a bounded YAML-frontmatter error without exposing source text."""

    match = _FRONTMATTER_RE.match(text)
    if not match:
        return None
    try:
        value = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        problem = getattr(exc, "problem", None) or exc.__class__.__name__
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}" if mark is not None else ""
        return f"{problem}{location}"[:240]
    if value is not None and not isinstance(value, dict):
        return "frontmatter must be a YAML mapping"
    return None


def _metadata_text(metadata: Mapping[str, Any]) -> str:
    keys = (
        "source",
        "source_url",
        "source_author",
        "capture_method",
        "generated_by",
        "generator",
        "model",
        "provider",
        "CMDS",
    )
    return " ".join(str(metadata.get(key) or "") for key in keys)


def _is_tiro_record(relative_path: str, metadata: Mapping[str, Any]) -> bool:
    path = PurePosixPath(relative_path)
    in_tiro_directory = len(path.parts) >= 2 and path.parts[:2] in {
        ("1.INPUT", "Meeting"),
        ("1.INPUT", "Recording"),
    }
    if not in_tiro_directory:
        return False
    source_values = " ".join(
        str(metadata.get(key) or "")
        for key in ("id", "source", "source_url", "web_url", "provider")
    )
    return (
        str(metadata.get("id") or "").casefold().startswith("tiro:")
        or "tiro.ooo" in source_values.casefold()
        or str(metadata.get("provider") or "").casefold() == "tiro"
    )


def classify_source_trust(relative_path: str, text: str) -> TrustAssessment:
    """Classify a Markdown document without treating directory as truth.

    Tiro records in both ``Meeting`` and ``Recording`` are attributable
    records. Their AI summary still needs to be checked against the transcript
    and unattributed statements must remain speaker-unknown.
    """

    relative = PurePosixPath(relative_path).as_posix()
    metadata = parse_frontmatter(text)
    metadata_text = _metadata_text(metadata)
    body_sample = text[:24_000]

    if _is_tiro_record(relative, metadata):
        return TrustAssessment(
            SourceTrust.ATTRIBUTED_RECORD,
            "귀속 가능한 Tiro 기록. AI 요약은 전사와 대조하고 화자가 연결되지 않은 발언은 화자 미상으로 둔다.",
        )

    if _AI_SOURCE_RE.search(metadata_text) or re.search(
        r"(?im)^#\s+(?:ChatGPT|Claude|Gemini)(?:'s)?\s+(?:Last Words|Response)",
        body_sample,
    ):
        note = "AI 생성 메모. 원출처와 대조하기 전에는 사실 근거가 아닌 가설로만 사용한다."
        if _VIRTUAL_SOURCE_RE.search(body_sample):
            note = "AI 생성 또는 가상 자료. 실제 사건의 증거로 사용하지 않고 모든 중심 주장을 독립 검증한다."
        return TrustAssessment(SourceTrust.AI_GENERATED, note)

    if _VIRTUAL_SOURCE_RE.search(metadata_text) or re.search(
        r"(?im)^\s*(?:>\s*)?\(?※?\s*가상\s*(?:사례|시나리오|예시)",
        body_sample,
    ):
        return TrustAssessment(
            SourceTrust.VIRTUAL,
            "가상 또는 가정 자료. 시나리오 검토에만 사용하며 실제 사건의 증거로 쓰지 않는다.",
        )

    if relative.startswith("2.OUTPUT/Wiki/"):
        return TrustAssessment(
            SourceTrust.WIKI_SYNTHESIS,
            "Wiki 종합물. 중요한 사실은 연결된 원출처까지 확인한다.",
        )

    if relative.startswith("2.OUTPUT/"):
        return TrustAssessment(
            SourceTrust.DERIVED_OUTPUT,
            "가공 산출물. 중요한 주장은 1.INPUT 원본이나 1차 근거까지 추적한다.",
        )

    if str(metadata.get("capture_method") or "").casefold() == "user-provided-text":
        return TrustAssessment(
            SourceTrust.USER_PROVIDED,
            "사용자가 제공한 캡처. 외부 주장은 가능한 경우 원문과 대조한다.",
        )

    if relative.startswith("1.INPUT/") and any(
        metadata.get(key) for key in ("source_url", "web_url", "url")
    ):
        return TrustAssessment(
            SourceTrust.EXTERNAL_CAPTURE,
            "외부 캡처. 출처 경로는 있으나 정확성이 자동 인증된 것은 아니다.",
        )

    if relative.startswith("1.INPUT/"):
        return TrustAssessment(
            SourceTrust.RAW_UNCLASSIFIED,
            "Raw 위치는 신뢰 등급이 아니다. 작성자와 원증거를 확인하기 전에는 검증 사실로 승격하지 않는다.",
        )

    return TrustAssessment(
        SourceTrust.DERIVED_OUTPUT,
        "가공 산출물. 중요한 주장은 원본 또는 1차 근거까지 추적한다.",
    )
