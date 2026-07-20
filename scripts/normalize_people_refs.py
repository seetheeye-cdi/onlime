#!/usr/bin/env python3
"""Normalize non-canonical people references across the vault.

Conservative mode: only applies SAFE transformations.
Dry-run by default. Use --apply to execute changes.

Safe transformations:
1. Explicit aliases (config: 잘다녕→김단영, 박도현 도도개발자→박도현)
2. Short People name → canonical stem (강준서 → 강준서_더해커톤 총괄...)
   Only when canonical stem STARTS WITH the old name.
3. Email/phone in people fields → resolved name

Skips:
- Wikilinks with display alias ([[X|Y]])
- Note-title-like links (contain -음성-, _Meeting, etc.)
- Non-People entity matches (projects, terms, etc.)
- Token-containment fuzzy matches (too many false positives)
"""

from __future__ import annotations

import re
import sys
import tarfile
import unicodedata
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from onlime.processors.name_resolver import VaultNameIndex, _ENTITY_DIRS
from onlime.processors.people_resolver import PeopleResolver

VAULT_ROOT = Path("~/Documents/Obsidian_sinc").expanduser()
BACKUP_DIR = Path("~/.onlime/backups").expanduser()

_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+?)(?:[|#][^\]]+)?\]\]")
_WIKILINK_WITH_ALIAS_RE = re.compile(r"\[\[([^\]|#]+?)\|[^\]]+\]\]")
_FM_LIST_ITEM_RE = re.compile(r"^- '?\[\[(.+?)\]\]'?\s*$")

# Patterns that indicate a note title, not an entity reference
_NOTE_TITLE_PATTERNS = re.compile(
    r"-음성-|_Meeting|_유튜브$|_주간회의|_사업계획서|_계약서|_미팅"
    r"|_인센티브|_특허|_HR|_연구|_민심|_선거|_기능|_철학|_목차|_문장"
    r"|_카피라이팅|_블로그|_env$|_ver\.|_컨택|_조직문화"
)

# People directories for checking if a match is a People entity
_PEOPLE_DIRS = {
    "1.INPUT/People",
    "2.OUTPUT/People/Active",
    "2.OUTPUT/People/Network",
    "2.OUTPUT/People/Reference",
}

# Scan directories
_SCAN_DIRS = [
    "1.INPUT/Recording",
    "1.INPUT/Meeting",
    "1.INPUT/Inbox",
    "1.INPUT/Article",
    "1.INPUT/Media",
    "2.OUTPUT/Daily",
    "2.OUTPUT/Projects",
    "2.OUTPUT/Explore",
    "2.OUTPUT/Think",
]


def _is_people_entity(stem: str, name_index: VaultNameIndex) -> bool:
    """Check if a stem corresponds to a People entity."""
    entity = name_index._by_stem.get(stem)
    return entity is not None and entity.category in _PEOPLE_DIRS


def _is_safe_people_rename(old: str, new: str, name_index: VaultNameIndex) -> bool:
    """Check if old→new is a safe People name normalization.

    Safe when:
    - new is a People entity
    - new stem starts with old name (강준서 → 강준서_더해커톤...)
    - OR old is a known alias in PeopleResolver explicit mappings
    """
    if not _is_people_entity(new, name_index):
        return False

    # Canonical stem starts with the old name (name → name_tags format)
    old_clean = old.strip()
    new_name_part = new.split("_", 1)[0].strip() if "_" in new else new.strip()

    # Exact name part match
    if old_clean == new_name_part:
        return True

    # Old name with parenthetical context → canonical with underscore
    # e.g., 조연우_고대 국제, PM → 조연우_고대 국제_PM
    old_name = old.split("_", 1)[0].strip() if "_" in old else old.strip()
    if old_name == new_name_part:
        return True

    return False


def _safe_resolve(
    old_name: str,
    resolver: PeopleResolver,
    name_index: VaultNameIndex,
) -> str | None:
    """Resolve with safety checks. Returns None if unsafe."""
    # Skip note-title-like links
    if _NOTE_TITLE_PATTERNS.search(old_name):
        return None

    # Try explicit alias first (always safe)
    if old_name in resolver._alias_to_stem:
        return resolver._alias_to_stem[old_name]

    # Try email (always safe)
    if "@" in old_name:
        lower = old_name.lower()
        if lower in resolver._email_to_stem:
            return resolver._email_to_stem[lower]
        return None

    # Try phone (always safe)
    from onlime.processors.people_resolver import _normalize_phone
    normalized = _normalize_phone(old_name)
    if len(normalized) >= 10 and normalized in resolver._phone_to_stem:
        return resolver._phone_to_stem[normalized]

    # Try VaultNameIndex — but only accept safe People renames
    matched = name_index.match(old_name)
    if matched and matched != old_name:
        if _is_safe_people_rename(old_name, matched, name_index):
            return matched

    return None


def _process_frontmatter(
    content: str, resolver: PeopleResolver, name_index: VaultNameIndex,
) -> tuple[str, list[tuple[str, str]]]:
    """Resolve people/attendees in YAML frontmatter."""
    changes: list[tuple[str, str]] = []

    if not content.startswith("---"):
        return content, changes

    end = content.find("\n---", 3)
    if end < 0:
        return content, changes

    fm = content[: end + 4]
    body = content[end + 4 :]

    lines = fm.split("\n")
    new_lines: list[str] = []
    in_people_field = False

    for line in lines:
        stripped = line.strip()

        # Detect start of people/attendees field
        if stripped in ("people:", "attendees:"):
            in_people_field = True
            new_lines.append(line)
            continue

        if in_people_field:
            m = _FM_LIST_ITEM_RE.match(stripped)
            if m:
                old_name = m.group(1).strip()
                resolved = _safe_resolve(old_name, resolver, name_index)
                if resolved and resolved != old_name:
                    new_line = line.replace(f"[[{old_name}]]", f"[[{resolved}]]")
                    new_lines.append(new_line)
                    changes.append((old_name, resolved))
                else:
                    new_lines.append(line)
                continue
            elif stripped.startswith("- "):
                # Non-wikilink list item (raw name/email)
                raw = stripped[2:].strip().strip("'\"")
                resolved = _safe_resolve(raw, resolver, name_index)
                if resolved and resolved != raw:
                    indent = line[: len(line) - len(line.lstrip())]
                    new_lines.append(f"{indent}- '[[{resolved}]]'")
                    changes.append((raw, resolved))
                else:
                    new_lines.append(line)
                continue
            else:
                # End of list
                in_people_field = False

        new_lines.append(line)

    if changes:
        return "\n".join(new_lines) + body, changes
    return content, changes


def _process_body_wikilinks(
    content: str, resolver: PeopleResolver, name_index: VaultNameIndex,
) -> tuple[str, list[tuple[str, str]]]:
    """Resolve people wikilinks in body text."""
    changes: list[tuple[str, str]] = []

    if content.startswith("---"):
        end = content.find("\n---", 3)
        if end >= 0:
            fm = content[: end + 4]
            body = content[end + 4 :]
        else:
            fm, body = "", content
    else:
        fm, body = "", content

    seen: dict[str, str | None] = {}

    def _replace(m: re.Match) -> str:
        full = m.group(0)

        # Skip wikilinks with display alias ([[X|Y]]) — intentional
        if "|" in full:
            return full

        original = m.group(1).strip()

        if original in seen:
            resolved = seen[original]
        else:
            resolved = _safe_resolve(original, resolver, name_index)
            seen[original] = resolved

        if not resolved or resolved == original:
            return full

        changes.append((original, resolved))
        return full.replace(f"[[{m.group(1)}", f"[[{resolved}", 1)

    new_body = _WIKILINK_RE.sub(_replace, body)

    if changes:
        return fm + new_body, changes
    return content, changes


def main() -> None:
    apply = "--apply" in sys.argv

    print(f"{'APPLY' if apply else 'DRY-RUN'} mode (conservative)")
    print(f"Vault: {VAULT_ROOT}")

    name_index = VaultNameIndex()
    name_index.build(VAULT_ROOT)

    resolver = PeopleResolver(name_index)
    resolver.build(VAULT_ROOT)
    print(f"Resolver: {resolver.stats}")

    all_changes: list[tuple[Path, list[tuple[str, str]]]] = []
    files_scanned = 0

    for rel_dir in _SCAN_DIRS:
        scan_dir = VAULT_ROOT / rel_dir
        if not scan_dir.is_dir():
            continue
        for md_file in scan_dir.rglob("*.md"):
            files_scanned += 1
            try:
                content = md_file.read_text("utf-8")
            except OSError:
                continue

            # Phase 1: frontmatter
            content, fm_changes = _process_frontmatter(content, resolver, name_index)
            # Phase 2: body wikilinks
            content, body_changes = _process_body_wikilinks(content, resolver, name_index)

            file_changes = fm_changes + body_changes
            if file_changes:
                all_changes.append((md_file, file_changes))
                rel = md_file.relative_to(VAULT_ROOT)
                for old, new in file_changes:
                    print(f"  {rel}: [[{old}]] -> [[{new}]]")

    print(f"\nScanned: {files_scanned} files")
    print(f"Files to update: {len(all_changes)}")
    total = sum(len(c) for _, c in all_changes)
    print(f"Total changes: {total}")

    if not apply:
        print("\nDry-run complete. Use --apply to execute.")
        return

    if not all_changes:
        print("Nothing to change.")
        return

    # Backup
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = BACKUP_DIR / f"pre_people_normalize_{ts}.tar.gz"
    print(f"\nBackup: {backup_path}")
    with tarfile.open(backup_path, "w:gz") as tar:
        for md_file, _ in all_changes:
            tar.add(md_file, arcname=str(md_file.relative_to(VAULT_ROOT)))

    # Apply
    for md_file, _ in all_changes:
        content = md_file.read_text("utf-8")
        content, _ = _process_frontmatter(content, resolver, name_index)
        content, _ = _process_body_wikilinks(content, resolver, name_index)
        md_file.write_text(content, encoding="utf-8")

    print(f"\nApplied {total} changes to {len(all_changes)} files.")


if __name__ == "__main__":
    main()
