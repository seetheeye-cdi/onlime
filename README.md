# Onlime

Onlime is a local-first personal AI operating system. It collects meetings,
messages, browser activity, files, and tasks into an Obsidian vault, keeps
operational state in SQLite, and compiles durable knowledge into an LLM-managed
Wiki.

## Storage model

| Layer | Default location | Purpose |
|---|---|---|
| Raw sources | `~/Documents/Obsidian_sinc/1.INPUT/` | Immutable source material |
| Durable Wiki | `~/Documents/Obsidian_sinc/2.OUTPUT/Wiki/` | Reviewed synthesis, actions, decisions, timelines |
| Operational DB | `~/.onlime/onlime.db` | Events, cursors, search, graph, knowledge registry |
| DB snapshots | `~/Documents/Obsidian_sinc/0.SYSTEM/LLM-Wiki/backups/` | Private, integrity-checked recovery copies |

Markdown is the human-readable source of truth. SQLite is the operational
index and ledger. Database files, vault content, credentials, and attachments
are intentionally excluded from this public repository.

## Setup

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e '.[dev]'
cp onlime.toml.example onlime.toml
.venv/bin/onlime setup
```

Set the vault path in `onlime.toml` if it is not
`~/Documents/Obsidian_sinc`, then start the daemon:

```bash
.venv/bin/onlime run
```

## LLM Wiki workflow

```bash
# One-screen state of the knowledge system
.venv/bin/onlime wiki status

# Register new, changed, derived, oversized, and malformed material
.venv/bin/onlime wiki scan

# Audit the whole history before any batch publication
.venv/bin/onlime wiki preflight

# Search with source-trust labels
.venv/bin/onlime wiki search "정치 참여"

# Read a bounded, redacted evidence window
.venv/bin/onlime wiki evidence \
  "1.INPUT/Meeting/example.md" "정치 참여"

# Create a grounded Socratic preparation packet
.venv/bin/onlime wiki prepare "정치적 중립성"
```

The full operating contract, migration rules, and skill usage are documented
in [docs/llm_wiki.md](docs/llm_wiki.md).

## Persistent database backup

```bash
.venv/bin/onlime db-backup
```

The daemon also checks hourly and creates at most one snapshot per day.
Snapshots use SQLite's online backup API, pass `PRAGMA integrity_check`, are
written atomically with mode `0600`, and are rotated by the configured
retention limit.

Set `state.backup_mirror_dir` in the private `onlime.toml` to mirror the same
verified snapshot into a mounted Google Drive, Dropbox, or other private
cloud-sync folder. The public example deliberately contains no account path.
A file existing in a local sync mount still does not prove that the provider
accepted it: verify the provider's activity log and remote version history.
This repository never contains or uploads a private snapshot.

## Safety

- `1.INPUT` is never rewritten by Wiki scanning or preflight.
- AI-generated, virtual, derived, and unattributed material cannot establish a
  verified fact.
- Tiro statements are attributed to a named speaker only when the transcript
  directly supports that attribution.
- There is no bulk-publish command. `wiki preflight` exits nonzero while
  duplicate, privacy, stale-index, oversized-file, or provenance findings
  remain.
- `wiki mark` is a single-source ledger operation; page-level citation and
  evidence-span review remains mandatory and is not yet mechanically proven.
- This feature adds code, documentation, skills, and synthetic tests to Git;
  it never adds the private vault or database snapshots.

## Development

```bash
.venv/bin/pytest -q
.venv/bin/ruff check src tests
```
