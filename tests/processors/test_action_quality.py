"""Tests for the action-item quality gate (PRD §9)."""

from __future__ import annotations

from datetime import date

from onlime.processors.action_quality import (
    apply_quality_gate,
    dedup_key,
    is_trivial,
    normalize_owner,
    sanitize_due,
    tag_layer,
)

TODAY = date(2026, 6, 30)


# --- 1. owner normalization -------------------------------------------------

def test_normalize_owner_self_aliases_to_empty():
    for alias in ["최동인", "동인", "나", "본인", "me", "I", "최동인님", "  동인  "]:
        assert normalize_owner(alias) == "", alias


def test_normalize_owner_keeps_real_person():
    assert normalize_owner("강준서") == "강준서"
    assert normalize_owner(" 김박사 ") == "김박사"


def test_normalize_owner_none_and_blank():
    assert normalize_owner(None) == ""
    assert normalize_owner("") == ""


# --- 2. trivial demotion ----------------------------------------------------

def test_is_trivial_chores():
    assert is_trivial("3층으로 올라가기")
    assert is_trivial("어제 날짜 피자 폐기하기")
    assert is_trivial("파스타 구매하기")
    assert is_trivial("전화번호 교환하기")
    # onlime-internal — never a real todo
    assert is_trivial("녹음된 음성 파일을 텍스트로 변환하기")


def test_is_trivial_keeps_substantive():
    assert not is_trivial("창당준비위 서류를 선관위에 제출하기")
    assert not is_trivial("해커톤 상금 정산 완료하기")
    assert not is_trivial("박이안을 대상으로 고소장 제출을 추진하기")


# --- 3. due sanitization ----------------------------------------------------

def test_sanitize_due_drops_past():
    # 6/25 call hallucinated a 5/31 due
    assert sanitize_due("2026-05-31", TODAY) == ""


def test_sanitize_due_keeps_future():
    assert sanitize_due("2026-07-10", TODAY) == "2026-07-10"


def test_sanitize_due_drops_malformed():
    assert sanitize_due("내일", TODAY) == ""
    assert sanitize_due("", TODAY) == ""
    assert sanitize_due(None, TODAY) == ""
    assert sanitize_due("2026-13-99", TODAY) == ""


# --- 4. dedup ---------------------------------------------------------------

def test_dedup_key_collapses_ending_variants():
    # same call re-extracted with slightly different phrasing
    a = dedup_key("티저 제작 현황 및 프로젝트 진행 상황을 단체 대화방에 공유하기")
    b = dedup_key("티저 제작 현황 및 프로젝트 진행 상황을 단체 대화방에 공유합니다")
    assert a == b


def test_apply_gate_removes_near_duplicates():
    items = [
        {"task": "해커톤 상금 정산 완료하기", "owner": "강준서", "due_date": ""},
        {"task": "해커톤 상금 정산 완료하기", "owner": "강준서", "due_date": ""},
        {"task": "해커톤 상금 정산을 완료하기", "owner": "강준서", "due_date": ""},
    ]
    out = apply_quality_gate(items, today=TODAY)
    assert len(out) == 1


def test_apply_gate_existing_keys_suppress():
    items = [{"task": "법인 설립 진행하기", "owner": "", "due_date": ""}]
    known = {dedup_key("법인 설립 진행하기")}
    out = apply_quality_gate(items, today=TODAY, existing_keys=known)
    assert out == []


# --- 5. ontology tagging ----------------------------------------------------

def test_tag_layer_by_keyword():
    assert tag_layer("창당준비위 서류 제출하기", "", "통화 유호현") == "AI당"
    assert tag_layer("박이안 고소장 제출", "", "통화 락윤") == "법률"
    assert tag_layer("월 예산표 제출하기", "", "통화 참치 조영선 대표님") == "참치상사"
    assert tag_layer("해커톤 상금 정산", "강준서", "통화 강준서") == "더해커톤"
    assert tag_layer("티저 영상 공유", "", "통화 임우석 BZCF") == "영상콘텐츠"
    assert tag_layer("200일 기념 아이디어 고민", "", "통화 잘다녕") == "개인"


def test_tag_layer_unknown_is_etc():
    assert tag_layer("아무 관련 없는 일", "", "통화 미상") == "기타"


# --- gate integration -------------------------------------------------------

def test_apply_gate_full_pipeline():
    items = [
        {"task": "법인 설립 진행하기", "owner": "최동인", "due_date": "2026-05-31",
         "source_note": "통화 김욱영"},          # self owner, past due, 스타트업
        {"task": "3층으로 올라가기", "owner": "박종한", "due_date": "",
         "source_note": "통화 박종한"},          # trivial
        {"task": "월 예산표를 조영선 대표에게 제출하기", "owner": "최동인",
         "due_date": "2026-07-10", "source_note": "통화 참치 조영선 대표님"},  # 참치, future due
    ]
    out = apply_quality_gate(items, today=TODAY)
    assert len(out) == 3

    law = next(i for i in out if "법인" in i["task"])
    assert law["owner"] == ""            # 최동인 → self
    assert law["due_date"] == ""         # past due dropped
    assert law["layer"] in ("스타트업", "법률")

    chore = next(i for i in out if "3층" in i["task"])
    assert chore["trivial"] is True
    assert chore["priority"] == "low"

    budget = next(i for i in out if "예산표" in i["task"])
    assert budget["due_date"] == "2026-07-10"
    assert budget["layer"] == "참치상사"
    assert budget["owner"] == ""
