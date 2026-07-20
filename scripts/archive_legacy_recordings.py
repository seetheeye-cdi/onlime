#!/usr/bin/env python3
"""Archive legacy local-STT recording stubs out of 1.INPUT/Recording.

Tiro is now the single hub for recordings/calls (see docs/tiro_refactor_plan.md).
The old local-audio → whisper pipeline left ~870 empty `[음성 파일]` placeholder
stubs in 1.INPUT/Recording. This moves those stubs to
2.OUTPUT/Archive/Recording-legacy/ (a MOVE, not a delete — fully reversible),
while PRESERVING every note that has real content (Plaud-era transcripts etc.).

Classification (a note is a STUB only if ALL hold):
  - contains the `[음성 파일]` placeholder marker, AND
  - has NO rich marker (개요|녹취록|대본 전문|주요 주제|## 전사|## 대화), AND
  - body text (minus the placeholder line) is < 100 chars, AND
  - is NOT `source: plaud`.

Dry-run by default. Pass --apply to move. A tar.gz backup of the whole
Recording folder is written to ~/.onlime/backups/ before any move.
"""

from __future__ import annotations

import argparse
import re
import sys
import tarfile
from datetime import datetime
from pathlib import Path

VAULT = Path.home() / "Documents" / "Obsidian_sinc"
REC_DIR = VAULT / "1.INPUT" / "Recording"
ARCHIVE_DIR = VAULT / "2.OUTPUT" / "Archive" / "Recording-legacy"
BACKUP_DIR = Path.home() / ".onlime" / "backups"

_RICH = re.compile(r"(개요|녹취록|대본 전문|주요 주제|## 전사|## 대화)")
_PLACEHOLDER = re.compile(r"\[음성 파일\][^\n]*")
_FM = re.compile(r"^---.*?---", re.S)


def is_stub(text: str) -> bool:
    if "[음성 파일]" not in text:
        return False
    if "source: plaud" in text or 'source: "plaud"' in text:
        return False
    if _RICH.search(text):
        return False
    body = _FM.sub("", text, count=1).strip()
    body_wo_placeholder = _PLACEHOLDER.sub("", body)
    return len(body_wo_placeholder.strip()) < 100


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="actually move files")
    args = ap.parse_args()

    if not REC_DIR.exists():
        print(f"not found: {REC_DIR}")
        return 1

    notes = sorted(REC_DIR.glob("*.md"))
    stubs = [f for f in notes if is_stub(f.read_text(encoding="utf-8", errors="ignore"))]
    preserved = len(notes) - len(stubs)

    print(f"Recording 노트: {len(notes)}  |  stub(이동): {len(stubs)}  |  보존: {preserved}")
    for f in stubs[:8]:
        print("  -", f.name)
    if len(stubs) > 8:
        print(f"  ... (+{len(stubs) - 8})")

    if not args.apply:
        print("\n[dry-run] --apply 를 주면 실제 이동합니다.")
        return 0

    # Backup the whole folder first (reversible safety net).
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = BACKUP_DIR / f"recording_archive_{ts}.tar.gz"
    with tarfile.open(backup, "w:gz") as tar:
        tar.add(REC_DIR, arcname="Recording")
    print(f"\n백업: {backup}")

    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    moved = 0
    for f in stubs:
        target = ARCHIVE_DIR / f.name
        n = 2
        while target.exists():
            target = ARCHIVE_DIR / f"{f.stem} ({n}){f.suffix}"
            n += 1
        f.rename(target)
        moved += 1
    print(f"이동 완료: {moved}개 → {ARCHIVE_DIR}")
    print(f"보존: {preserved}개 (Plaud rich + 본문 있는 노트)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
