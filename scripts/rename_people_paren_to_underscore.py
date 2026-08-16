#!/usr/bin/env python3
"""Rename parenthesized People files to underscore format + update wikilinks.

Dry-run by default. Use --apply to execute.

Renames:
- 김동희(한성 6기)_개발_포커 → 김동희_한성 6기, 개발, 포커
- 나정현(한성 3기)_PD, 영상 → 나정현_한성 3기, PD, 영상
- 김영진(한성 7기) → 김영진_한성 7기
- 김예지(한성 5기) → 김예지_한성 5기
- 김유신(한성 6기)_전기정보 → 김유신_한성 6기, 전기정보
- 김종대(김대중 손자) → 김종대_김대중 손자
- 김지민(한성 3기) → 김지민_한성 3기
- 서동현(한성 8기) → 서동현_한성 8기
- 이소현(한성 5기) _화장품_패션 → 이소현_한성 5기, 화장품, 패션
- 이신향(한성 8기) → 이신향_한성 8기
- 최세영 (한성 4기) → 최세영_한성 4기
- 최현민 (한성 9기 총무)_개발 → 최현민_한성 9기 총무, 개발
- 박주빈_참치상사 PM → 박주빈_왓챠 PM
"""

from __future__ import annotations

import re
import sys
import tarfile
from datetime import datetime
from pathlib import Path

VAULT_ROOT = Path("~/Documents/Obsidian_sinc").expanduser()
BACKUP_DIR = Path("~/.onlime/backups").expanduser()

# old_stem → new_stem
RENAMES: dict[str, str] = {
    "김동희(한성 6기)_개발_포커": "김동희_한성 6기, 개발, 포커",
    "나정현(한성 3기)_PD, 영상": "나정현_한성 3기, PD, 영상",
    "김영진(한성 7기)": "김영진_한성 7기",
    "김예지(한성 5기)": "김예지_한성 5기",
    "김유신(한성 6기)_전기정보": "김유신_한성 6기, 전기정보",
    "김종대(김대중 손자)": "김종대_김대중 손자",
    "김지민(한성 3기)": "김지민_한성 3기",
    "서동현(한성 8기)": "서동현_한성 8기",
    "이소현(한성 5기) _화장품_패션": "이소현_한성 5기, 화장품, 패션",
    "이신향(한성 8기)": "이신향_한성 8기",
    "최세영 (한성 4기)": "최세영_한성 4기",
    "최현민 (한성 9기 총무)_개발": "최현민_한성 9기 총무, 개발",
    "박주빈_참치상사 PM": "박주빈_왓챠 PM",
}


def _find_file(stem: str) -> Path | None:
    """Find a .md file by stem anywhere under People dirs."""
    for d in ["1.INPUT/People", "2.OUTPUT/People/Active", "2.OUTPUT/People/Network", "2.OUTPUT/People/Reference"]:
        p = VAULT_ROOT / d / f"{stem}.md"
        if p.exists():
            return p
    return None


def _rewrite_wikilinks(old: str, new: str, vault_root: Path) -> list[Path]:
    """Rewrite [[old...]] → [[new...]] across all .md files in vault."""
    # Match [[old_stem]] or [[old_stem|...]] or [[old_stem#...]]
    pattern = re.compile(r"\[\[" + re.escape(old) + r"(?=[\]\|#])")
    replacement = f"[[{new}"

    changed_files: list[Path] = []
    for md_file in vault_root.rglob("*.md"):
        try:
            content = md_file.read_text("utf-8")
        except OSError:
            continue

        new_content = pattern.sub(replacement, content)
        if new_content != content:
            changed_files.append(md_file)
            md_file.write_text(new_content, encoding="utf-8")

    return changed_files


def main() -> None:
    apply = "--apply" in sys.argv

    print(f"{'APPLY' if apply else 'DRY-RUN'} mode")
    print(f"Vault: {VAULT_ROOT}")
    print(f"Renames: {len(RENAMES)}\n")

    # Verify all source files exist
    file_map: dict[str, Path] = {}
    for old_stem in RENAMES:
        p = _find_file(old_stem)
        if p:
            file_map[old_stem] = p
            print(f"  FOUND: {p.relative_to(VAULT_ROOT)}")
        else:
            print(f"  MISSING: {old_stem}")

    print(f"\nFound {len(file_map)}/{len(RENAMES)} files")

    if not apply:
        # Dry-run: count wikilink references
        total_refs = 0
        for old_stem, new_stem in RENAMES.items():
            pattern = re.compile(r"\[\[" + re.escape(old_stem) + r"(?=[\]\|#])")
            count = 0
            for md_file in VAULT_ROOT.rglob("*.md"):
                try:
                    content = md_file.read_text("utf-8")
                except OSError:
                    continue
                matches = pattern.findall(content)
                if matches:
                    count += len(matches)
            if count:
                print(f"  [[{old_stem}]] → [[{new_stem}]]: {count} refs")
                total_refs += count

        print(f"\nTotal wikilink refs to rewrite: {total_refs}")
        print("Dry-run complete. Use --apply to execute.")
        return

    if not file_map:
        print("No files to rename.")
        return

    # Backup
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = BACKUP_DIR / f"pre_paren_rename_{ts}.tar.gz"
    print(f"\nBackup: {backup_path}")
    with tarfile.open(backup_path, "w:gz") as tar:
        for old_stem, src_path in file_map.items():
            tar.add(src_path, arcname=str(src_path.relative_to(VAULT_ROOT)))

    # Phase 1: Rename files
    print("\n--- Phase 1: Rename files ---")
    for old_stem, src_path in file_map.items():
        new_stem = RENAMES[old_stem]
        new_path = src_path.parent / f"{new_stem}.md"
        src_path.rename(new_path)
        print(f"  {src_path.name} → {new_path.name}")

    # Phase 2: Rewrite wikilinks
    print("\n--- Phase 2: Rewrite wikilinks ---")
    total_link_files = 0
    for old_stem, new_stem in RENAMES.items():
        changed = _rewrite_wikilinks(old_stem, new_stem, VAULT_ROOT)
        if changed:
            total_link_files += len(changed)
            print(f"  [[{old_stem}]] → [[{new_stem}]]: {len(changed)} files")

    print(f"\nDone. Renamed {len(file_map)} files, updated links in {total_link_files} files.")


if __name__ == "__main__":
    main()
