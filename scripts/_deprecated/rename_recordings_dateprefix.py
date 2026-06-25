#!/usr/bin/env python3
"""Recording 파일명에 YYYY-MM-DD 날짜 접두사 추가.

기존 녹음 파일의 frontmatter에서 created/recorded_at 날짜를 읽어
파일명 앞에 YYYY-MM-DD 형식으로 붙임.

Usage:
    python scripts/rename_recordings_dateprefix.py          # dry-run
    python scripts/rename_recordings_dateprefix.py --apply  # 실제 적용
"""

import re
import sys
import unicodedata
from pathlib import Path

VAULT = Path.home() / "Documents" / "Obsidian_sinc"
REC_DIR = VAULT / "1.INPUT" / "Recording"

# YYYY-MM-DD prefix pattern
DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\s")
# Old YYMMDD prefix (e.g., "260406 음성사서함 연결 안내-음성-통화")
OLD_YYMMDD_PREFIX_RE = re.compile(r"^(\d{6})\s+(.+)")
# Old YYYYMMDD suffix in title (e.g., "핵심 시놉시스 20260223-음성-대면")
OLD_DATE_SUFFIX_RE = re.compile(r"\s+\d{8}(-음성-)")
# Old date+time filenames like "2026-03-21 15 36 17-음성-대면"
OLD_DATETIME_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s+\d{2}\s+\d{2}\s+\d{2}(-음성-)")
# Unprocessed files
SKIP_PREFIX = "[음성 파일]"

# Obsidian forbidden chars
FORBIDDEN_RE = re.compile(r'[?":*|<>\\]')


def parse_date_from_frontmatter(path: Path) -> str | None:
    """Extract date from frontmatter created/recorded_at field."""
    text = path.read_text("utf-8", errors="replace")
    text = unicodedata.normalize("NFC", text)

    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    if end == -1:
        return None
    fm = text[3:end]

    for field in ("recorded_at", "created"):
        m = re.search(rf"^{field}:\s*['\"]?(\d{{4}}-\d{{2}}-\d{{2}})", fm, re.MULTILINE)
        if m:
            return m.group(1)

    # Try YYYYMMDD in created (rare)
    m = re.search(r"^created:\s*['\"]?(\d{4})(\d{2})(\d{2})", fm, re.MULTILINE)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"

    return None


def compute_new_stem(old_stem: str, date_str: str) -> str:
    """Compute new filename stem with YYYY-MM-DD prefix."""
    # Already has correct YYYY-MM-DD prefix
    if DATE_PREFIX_RE.match(old_stem):
        return old_stem

    working = old_stem

    # Strip old "2026-03-21 15 36 17" datetime prefix → use the date part
    m = OLD_DATETIME_PREFIX_RE.match(working)
    if m:
        rest = working[m.end() - len(m.group(2)):]  # keep "-음성-대면"
        return f"{m.group(1)}{rest}"

    # Strip old YYMMDD prefix (e.g., "260406 ..." → "...")
    m = OLD_YYMMDD_PREFIX_RE.match(working)
    if m:
        working = m.group(2)

    # Strip old YYYYMMDD suffix (e.g., "핵심 시놉시스 20260223-음성-" → "핵심 시놉시스-음성-")
    working = OLD_DATE_SUFFIX_RE.sub(r"\1", working)

    # Prepend YYYY-MM-DD date
    return f"{date_str} {working}"


def update_title_in_content(content: str, old_title: str, new_title: str) -> str:
    """Update title field in frontmatter and H1 heading."""
    old_escaped = re.escape(old_title)
    content = re.sub(
        rf"^(title:\s*)['\"]?{old_escaped}['\"]?\s*$",
        f"\\1'{new_title}'",
        content,
        count=1,
        flags=re.MULTILINE,
    )

    # Update H1 if it contains old title (might have people prefix like "최동인 - ")
    content = re.sub(
        rf"^(#\s+(?:.*?\s*-\s*)?){re.escape(old_title)}\s*$",
        f"\\g<1>{new_title}",
        content,
        count=1,
        flags=re.MULTILINE,
    )

    return content


def main():
    apply = "--apply" in sys.argv
    if not apply:
        print("=== DRY RUN (--apply 로 실제 적용) ===\n")

    files = sorted(REC_DIR.glob("*.md"))
    rename_count = 0
    skip_count = 0
    already_count = 0
    collisions = []

    # First pass: build target map to detect collisions
    rename_plan: list[tuple[Path, str, str]] = []  # (path, new_stem, date_str)

    for path in files:
        stem = unicodedata.normalize("NFC", path.stem)

        if stem.startswith(SKIP_PREFIX):
            skip_count += 1
            continue

        if DATE_PREFIX_RE.match(stem):
            already_count += 1
            continue

        date_str = parse_date_from_frontmatter(path)
        if not date_str:
            print(f"  SKIP (no date): {path.name}")
            skip_count += 1
            continue

        new_stem = compute_new_stem(stem, date_str)
        if new_stem == stem:
            already_count += 1
            continue

        # Sanitize
        new_stem = FORBIDDEN_RE.sub(" ", new_stem)
        new_stem = re.sub(r"\s+", " ", new_stem).strip().rstrip(".")

        rename_plan.append((path, new_stem, date_str))

    # Detect collisions: group by target stem
    target_map: dict[str, list[tuple[Path, str]]] = {}
    for path, new_stem, date_str in rename_plan:
        target_map.setdefault(new_stem, []).append((path, date_str))

    # Process renames
    used_targets: set[str] = set()
    for path, new_stem, date_str in rename_plan:
        group = target_map[new_stem]

        final_stem = new_stem
        if len(group) > 1:
            # Collision: keep larger file as-is, smaller gets (2) suffix
            # But first check if target already exists on disk
            if new_stem in used_targets:
                final_stem = new_stem + " (2)"
            # Also check if a file with this name already exists (already renamed or pre-existing)
            elif (path.parent / (new_stem + ".md")).exists():
                existing = path.parent / (new_stem + ".md")
                if existing != path:
                    # Compare sizes: larger wins the clean name
                    if path.stat().st_size >= existing.stat().st_size:
                        # Current file is bigger - it gets the name, but existing already has it
                        final_stem = new_stem + " (2)"
                    else:
                        final_stem = new_stem + " (2)"

        used_targets.add(final_stem)
        new_name = final_stem + ".md"
        new_path = path.parent / new_name

        # Safety: if target already exists and isn't us
        if new_path.exists() and new_path != path:
            final_stem = final_stem + " (2)" if not final_stem.endswith(" (2)") else final_stem + " (3)"
            new_name = final_stem + ".md"
            new_path = path.parent / new_name

        old_stem = unicodedata.normalize("NFC", path.stem)

        if len(group) > 1:
            collision_note = " ⚠ COLLISION" if final_stem != new_stem else ""
            print(f"  {path.name}")
            print(f"    → {new_name}{collision_note}")
        else:
            print(f"  {path.name}")
            print(f"    → {new_name}")

        if apply:
            content = path.read_text("utf-8", errors="replace")
            content = unicodedata.normalize("NFC", content)

            tm = re.search(r"^title:\s*['\"]?(.*?)['\"]?\s*$", content, re.MULTILINE)
            if tm:
                current_title = tm.group(1)
                content = update_title_in_content(content, current_title, final_stem)

            path.write_text(content, "utf-8")
            path.rename(new_path)

        rename_count += 1

    print(f"\n총: {len(files)}개, 리네임: {rename_count}개, 스킵: {skip_count}개, 이미완료: {already_count}개")
    if not apply and rename_count > 0:
        print("\n실제 적용하려면: python scripts/rename_recordings_dateprefix.py --apply")


if __name__ == "__main__":
    main()
