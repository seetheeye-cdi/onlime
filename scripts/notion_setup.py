#!/usr/bin/env python3
"""One-shot Notion setup: create the 회의록 database + sync existing Tiro notes.

Prereq: a Notion internal integration token in Keychain
(`security add-generic-password -s onlime -a notion-api-key -w '<TOKEN>' -U`)
or the NOTION_TOKEN env var, AND the integration shared with a parent page.

Usage:
  python scripts/notion_setup.py --list                 # list shared pages (find parent)
  python scripts/notion_setup.py --parent <page_id>     # create DB under that page
  python scripts/notion_setup.py --parent <page_id> --sync   # + sync vault Tiro notes
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from onlime.config import get_settings  # noqa: E402
from onlime.outputs import notion  # noqa: E402
from onlime.security.secrets import get_secret_or_env  # noqa: E402


def _token() -> str:
    s = get_settings()
    return get_secret_or_env(s.notion.api_key_account, "NOTION_TOKEN")


async def cmd_list(client: notion.NotionClient) -> None:
    pages = await client.search(object_type="page")
    print(f"integration이 접근 가능한 페이지 {len(pages)}개:")
    for p in pages[:40]:
        title = ""
        for prop in (p.get("properties") or {}).values():
            if prop.get("type") == "title" and prop["title"]:
                title = prop["title"][0].get("plain_text", "")
                break
        if not title:
            title = (p.get("child_page") or {}).get("title", "(제목 없음)")
        print(f"  {p['id']}  {title[:50]}")
    if not pages:
        print("  (없음 — 페이지를 integration과 공유했는지 확인: 페이지 ... → Connections)")


async def cmd_create(client: notion.NotionClient, parent: str, do_sync: bool) -> None:
    db = await client.create_database(parent, "회의록")
    db_id = db["id"]
    s = get_settings()
    out = Path(s.notion.database_id_file).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(db_id, encoding="utf-8")
    print(f"✅ 회의록 DB 생성: {db_id}")
    print(f"   db_id 저장: {out}")

    if not do_sync:
        return
    vault = s.vault.root.expanduser()
    synced = await client.all_tiro_guids(db_id)
    created = 0
    for d in (vault / "1.INPUT/Recording", vault / "1.INPUT/Meeting"):
        if not d.exists():
            continue
        for f in sorted(d.glob("*.md")):
            note = notion.parse_vault_note(f)
            guid = note.get("tiro_guid")
            if not guid or guid in synced:
                continue
            try:
                await client.create_meeting_page(db_id, note)
                synced.add(guid)
                created += 1
            except Exception as exc:
                print(f"  ! 실패 {f.name}: {exc}")
    print(f"✅ vault Tiro 노트 {created}개 → Notion 회의록 DB")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true", help="list shared pages")
    ap.add_argument("--parent", help="parent page id to create the DB under")
    ap.add_argument("--sync", action="store_true", help="also sync vault Tiro notes")
    args = ap.parse_args()

    try:
        token = _token()
    except RuntimeError:
        print("토큰 없음. Keychain onlime/notion-api-key 또는 NOTION_TOKEN 필요.")
        return 1

    client = notion.NotionClient(token, get_settings().notion.request_timeout_seconds)
    if args.list or not args.parent:
        await cmd_list(client)
        if not args.parent:
            print("\n--parent <page_id> 로 DB 생성하세요.")
        return 0
    await cmd_create(client, args.parent, args.sync)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
