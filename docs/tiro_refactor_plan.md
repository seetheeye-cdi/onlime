# Onlime → Tiro 중심 재설계: 20-에이전트 피드백 종합 + 실행계획

생성: 2026-06-25 · 근거: 20개 리뷰 에이전트 (StructuredOutput), 실측 인벤토리

## 1. 한 줄 결론
재설계 방향(로컬 STT 제거 + Tiro 단일 허브)은 **옳다**. 단 "음성파일 플로우 삭제"는 **코드 제거**이지 **데이터 삭제가 아니다**. 과거 자산 일부는 Tiro로 영구 복구 불가하므로 **백업·검증을 먼저** 한 뒤 단계적으로 제거한다.

## 2. 데이터 손실 실측 (가장 중요)
- 로컬 오디오 ~1,007개, vault `1.INPUT/Recording` 노트 1,088개.
- 그중 **864개(80%)는 `[음성 파일]` placeholder 스텁**(STT 미실행/실패, 659개 <500B) — 가치 낮음.
- **94개만 본문 있는 rich 노트이며 전부 Plaud-era**(`source: plaud`, 2026-01-07~03-17). Plaud는 별도 기기/앱 → **Tiro API에 존재하지 않아 백필 불가**.
- Tiro 시작: 2026-06-24. 3월~6월 회의/통화는 Plaud가 잡았고 Tiro엔 없음.
- ⇒ **94개 Plaud rich 노트 = 영구 보존 대상. 864개 스텁 = (백업 후) 정리 가능.**

## 3. Tiro API 실제 스키마 (추측 금지)
- `sourceType` 분포: `recording`(74), `offline-mode`(3), `live-voice`(1), `onboarding`(1).
- ⚠️ **sourceType은 통화/회의/메모를 구분하지 않는다.** "통화 X" 구분은 사용자가 입력한 **제목 프리픽스**뿐. → 폴더 분류는 제목 휴리스틱이어야 함.
- `list_notes`에 **페이지네이션 없음**(get_paragraphs에만 cursor) → 전량 백필하려면 list에 cursor 루프 추가 필요.

## 4. 현재 Tiro 경로의 구조적 결함 (다수 에이전트 합의)
1. **content_type=MESSAGE**라 엔진의 1급 처리(템플릿·daily note·heavy lane)를 전부 우회.
2. **daily note에 한 줄도 안 쌓임** (append 분기가 VOICE/PHOTO/LINK만) → "차곡차곡" 정면 위배.
3. **fast lane 점유**: Tiro는 무거운 작업(페이지네이션+요약)인데 메시지용 fast 워커를 잡아 텔레그램 블로킹.
4. **참석자→People CRM 단절**: participants가 metadata에만 있고 processed.people로 안 흘러 People 연결·액션아이템 owner 추론 0.
5. **제목 중복**("전종범 영상전종범 영상"), **참석자/Tiro요약 위키링크 미적용**, **날짜 프리픽스 없음**(동명 덮어쓰기 위험).
6. **timezone**: createdAt UTC 미변환 → daily note 날짜 버킷 어긋남.
7. **갱신 미반영**: `tiro:{guid}` 영구 dedup → Tiro에서 재전사/수정해도 vault 갱신 안 됨.
8. **at-least-once 부재**(P0): Tiro 이벤트는 in-memory 큐에만 → 데몬 사망 시 유실 + lookback 지나면 재취득 불가.

## 5. 안전 제거 분석
- `processors/stt.py`: `_enrich_voice`가 유일 호출자 → 깨끗이 제거 가능.
- `gdrive.py`: **오디오+사진 공용 워처** → 오디오 확장자만 제거, 사진 보존(통째 삭제 금지).
- engine VOICE 블록: `_enrich_voice`/`_parse_recording_filename`/`_SAMSUNG_CALL_RE`/`recording_info` 참조/제목포맷/daily 이모지 — **한 커밋으로 묶어** 제거(부분 제거 시 NameError).
- 부수 이득: venv ~524MB 회수(torch 403M는 pyannote 미설치 고아, 즉시 제거 가능).

## 6. 실행계획 (순서 엄수: 검증 → 승격 → 제거 → 마이그레이션 → 테스트)

### Phase 0 — 백업·검증 (파괴 작업 전 필수, 무손실)
- [ ] `1.INPUT/Recording` 1,088개 .md tar.gz 백업 → `~/.onlime/backups/`.
- [ ] `scripts/verify_tiro_coverage.py`(신규, dry-run): 로컬 오디오 ↔ vault 노트 ↔ Tiro 전량(list cursor 루프) 매칭, "로컬에만 있는" 집합 출력. 이 집합 확인 전 삭제 금지.
- [ ] 94 Plaud rich / 864 stub 분류 리포트(잠금 목록 고정).

### Phase 1 — Tiro를 1급 시민으로 승격 (비파괴, 즉시 가치) ⭐
- [ ] `models.py`: `ContentType.CONVERSATION`(또는 MEETING) 추가.
- [ ] `tiro.py:_build_event`: 새 타입 emit, 첫 줄 title 제거(제목은 metadata로), timezone→KST, updatedAt/hash 추가.
- [ ] `engine`: source==TIRO 분기 — participants→PeopleResolver→processed.people, Tiro요약 wikilink+한문장한줄, 제목 `YYYY-MM-DD {주제}`, **daily note append**(🎙️/📞), heavy-lane 라우팅.
- [ ] `templates/tiro.md.j2`: 참석자([[위키링크]])/Tiro요약/액션/전사(화자태그) 구조.
- [ ] `categorizer`: Tiro 전용 라우팅(제목 "통화" 휴리스틱).
- [ ] cursor 기반 폴링(+overlap), HTTP 재시도/429/타임아웃 견고화.

### Phase 2 — 로컬 음성 파이프라인 제거 (파괴, Phase 0·1 완료 후) ⚠️
- [ ] ⚠️ `stt.py` 삭제, `STTSettings`/`[stt]` 삭제, `faster-whisper`+`torch` 의존성 제거 + venv 재생성.
- [ ] ⚠️ engine VOICE 블록 일괄 삭제(위 5절). `gdrive.py` 오디오 확장자만 제거(사진 보존).
- [ ] ⚠️ telegram `_handle_voice`: "Tiro로 녹음" 안내로 전환 or 비활성.
- [ ] 폐기 스크립트 `_deprecated/` 이동(rename_recordings*, migrate_meetings).

### Phase 3 — 기존 자산 마이그레이션 (파괴, 신중) ⚠️
- [ ] ⚠️ 864 stub 정리(다중조건 dry-run→확인→archive 또는 삭제). 94 Plaud 보존.
- [ ] 폴더 단일화(아래 결정 사항).

### Phase 4 — 테스트
- [ ] `test_engine_tiro_pipeline.py`: daily note 적립·제목·라우팅. voice 부활 방지 negative test.

## 7. 사람 결정 필요 (에이전트가 명시)
- **폴더 구조**: 단일 `1.INPUT/Meeting` vs 통화/회의 분리 vs 신규 Conversation 트리.
- **864 스텁**: 보존 / 아카이브 / (백업 후) 삭제.
- **제거 시점**: Phase 0 검증 통과 후 자동 진행 vs 단계별 체크인.
