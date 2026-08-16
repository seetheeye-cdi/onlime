"""Action-item quality gate.

Cleans raw LLM-extracted action items before they become real todos
(confirmation cards → TaskFeed → Obsidian/Linear). Applies five filters
(PRD §9 docs/secretary_bot_prd.md):

  1. owner normalization — self aliases (최동인/동인/나/…) → "" so the
     downstream resolver maps them to None (= self).
  2. trivial demotion     — movement/purchase/disposal/transcription chores
     → priority="low" (kept, not deleted, so they can be batched/folded).
  3. due sanitization     — drop past or implausible due dates that the LLM
     hallucinated from "내일"/relative phrasing.
  4. dedup                — collapse near-duplicate task texts within the
     batch and against already-known task keys.
  5. ontology tagging     — map each item to an AI당 layer via owner /
     source-note person / task keywords.

Pure functions, no I/O — easy to unit test and to run over the existing
backlog read-only.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from difflib import SequenceMatcher
from typing import Any

import structlog

logger = structlog.get_logger()

# --- 1. owner normalization -------------------------------------------------

# Lower-cased aliases that all mean "me" (최동인). _resolve_owner in
# action_lifecycle also guards these, but normalizing here keeps the
# confirmation card + daily-todo + Linear paths consistent too.
SELF_ALIASES: frozenset[str] = frozenset({
    "최동인", "동인", "나", "본인", "self", "me", "i", "동인님", "최동인님",
})


def normalize_owner(owner: str | None) -> str:
    """Return "" when owner refers to self, else the trimmed owner."""
    raw = (owner or "").strip()
    if not raw:
        return ""
    if raw.casefold() in {a.casefold() for a in SELF_ALIASES}:
        return ""
    return raw


# --- 2. trivial demotion ----------------------------------------------------

# Substrings that mark a chore the secretary should fold away, not surface.
# Kept deliberately conservative: a false "low" only buries an item one tier,
# it never deletes it.
_TRIVIAL_PATTERNS: tuple[str, ...] = (
    "올라가기", "내려가기", "이동하기", "귀가", "집에 가",
    "구매하기", "사오기", "사두기", "결제하기",
    "폐기", "버리기", "정리해 두", "정리해두",
    "전화번호 교환", "번호 교환", "연락처 교환",
    # onlime already does these automatically — never a user todo:
    "텍스트로 변환", "트랜스크립", "음성 파일 전달", "음성 파일을 텍스트",
    "녹음된 음성", "음성 녹음 파일",
)


def is_trivial(task: str) -> bool:
    """Heuristic: True if the task is a low-value chore or onlime-internal."""
    t = task.strip()
    if len(t) <= 6:  # "3층으로" 같은 단편
        return True
    return any(pat in t for pat in _TRIVIAL_PATTERNS)


# --- 3. due sanitization ----------------------------------------------------

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def sanitize_due(due: str | None, today: date) -> str:
    """Drop malformed or past due dates; keep only plausible future dates.

    The extractor frequently hallucinates a due (e.g. a 6/25 call yields
    "due 2026-05-31"). A due strictly before *today* is more likely noise
    than a real deadline, so we clear it rather than surface a fake overdue.
    """
    raw = (due or "").strip()
    if not raw or not _ISO_DATE_RE.match(raw):
        return ""
    try:
        parsed = date.fromisoformat(raw)
    except ValueError:
        return ""
    if parsed < today:
        return ""
    return raw


# --- 4. dedup ---------------------------------------------------------------

_PUNCT_RE = re.compile(r"[\s()\[\]{}.,!?·•\-—~/:;'\"]+")
# Korean verb endings that vary across re-extractions of the same call.
_ENDING_RE = re.compile(r"(하기|하세요|할것|합니다|해주세요|진행하기|완료하기)$")
# Leading 'YYYY-MM-DD ' prefix that the engine adds on re-processing, so the
# same call shows up as both '통화 마루형' and '2026-06-25 통화 마루형'.
_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\s+")


def normalize_source(source_note: str | None) -> str:
    """Strip the date prefix so re-processed notes map to one source."""
    s = (source_note or "").strip()
    return _DATE_PREFIX_RE.sub("", s)


def dedup_key(task: str) -> str:
    """Normalized key for near-duplicate detection."""
    t = unicodedata.normalize("NFKC", task).strip().casefold()
    t = _PUNCT_RE.sub("", t)
    t = _ENDING_RE.sub("", t)
    return t


# Conservative on purpose: a confirmation card lets the user dismiss a
# surviving duplicate, but a wrongly-merged item is lost forever. So we only
# collapse clear duplicates here and leave semantic dedup to the LLM that
# composes the confirmation/brief batch. Same-source re-extractions get a
# slightly looser bar than cross-source ones.
_SAME_SOURCE_THRESHOLD = 0.75
_CROSS_SOURCE_THRESHOLD = 0.90


def _is_near_dup(
    key: str, source: str, seen: list[tuple[str, str]]
) -> bool:
    for s_key, s_src in seen:
        if key == s_key:
            return True
        threshold = _SAME_SOURCE_THRESHOLD if source and source == s_src else _CROSS_SOURCE_THRESHOLD
        # cheap length guard before the O(n) ratio
        if abs(len(key) - len(s_key)) > max(len(key), len(s_key)) * 0.5:
            continue
        if SequenceMatcher(None, key, s_key).ratio() >= threshold:
            return True
    return False


# --- 5. ontology tagging ----------------------------------------------------

# layer label → keywords found in task text OR source-note title.
# Order matters: earlier layers win on ties.
LAYER_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("AI당", ("창당", "선관위", "총선", "당원", "정당", "창당준비", "유호현", "기본소득", "정책")),
    ("법률", ("고소", "고소장", "변호사", "소송", "계약서", "삼일회계", "락윤", "법인 설립", "법인설립")),
    ("참치상사", ("참치", "조영선", "콜센터", "예산표", "퇴직금", "연월차", "chamchi")),
    ("더해커톤", ("해커톤", "코파운더", "커밋", "강준서", "우경", "상금")),
    ("AIPL", ("논문", "연구", "세미나", "아감벤", "하이데거", "철학", "한성", "nextnobel", "민주주의")),
    ("영상콘텐츠", ("티저", "촬영", "인터뷰", "편집", "다빈치", "로토스코핑", "영상", "전종범",
                  "임우석", "김종명", "심정혁", "스튜디오", "출연자", "감독", "대본",
                  "스크립트", "팟캐스트", "녹음실", "콘텐츠")),
    ("스타트업", ("법인", "vc", "투자", "클로브", "김욱영", "패키지", "비즈니스 모델", "bm",
                "매거진", "스타트업", "홍보", "에이전시", "마케팅", "서비스 출시",
                "플랫폼", "파트너십", "세일즈", "대구 프로젝트")),
    ("개인", ("김단영", "단영", "200일", "파스타", "피자", "아빠", "귀가", "잘다녕")),
)


def tag_layer(task: str, owner: str, source_note: str) -> str:
    """Best-effort AI당 ontology layer for an action item.

    A named owner is the strongest signal (it's *whose* layer the work sits
    in), so an owner match wins over an incidental source-note keyword
    (e.g. owner '심정혁' → 영상콘텐츠, not the '참치PD' in the note title).
    """
    if owner:
        o = owner.casefold()
        for layer, kws in LAYER_KEYWORDS:
            if any(kw.casefold() in o for kw in kws):
                return layer
    hay = f"{task} {source_note}".casefold()
    for layer, kws in LAYER_KEYWORDS:
        if any(kw.casefold() in hay for kw in kws):
            return layer
    return "기타"


# --- gate orchestrator ------------------------------------------------------

def apply_quality_gate(
    items: list[dict[str, Any]],
    *,
    today: date | None = None,
    existing_keys: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Run the five filters over a batch of extracted action items.

    Mutates copies (originals untouched). Returns deduped, cleaned items
    with normalized ``owner``/``due_date`` and added ``priority`` + ``layer``.
    ``existing_keys`` lets the caller suppress items already known
    (e.g. dedup against the live TaskFeed).
    """
    today = today or date.today()
    seen: list[tuple[str, str]] = []
    known = set(existing_keys or set())
    out: list[dict[str, Any]] = []

    for item in items:
        task = str(item.get("task", "")).strip()
        if not task:
            continue
        source = normalize_source(item.get("source_note"))
        key = dedup_key(task)
        if key in known or _is_near_dup(key, source, seen):
            continue
        seen.append((key, source))

        owner = normalize_owner(item.get("owner"))
        due = sanitize_due(item.get("due_date"), today)
        trivial = is_trivial(task)
        priority = "low" if trivial else (item.get("priority") or "normal")
        layer = tag_layer(task, owner, str(item.get("source_note", "")))

        cleaned = {
            **item,
            "task": task,
            "owner": owner,
            "due_date": due,
            "priority": priority,
            "layer": layer,
            "trivial": trivial,
        }
        out.append(cleaned)

    logger.info(
        "action_quality.gate",
        received=len(items),
        kept=len(out),
        trivial=sum(1 for i in out if i["trivial"]),
    )
    return out
