# LLM Wiki operating guide

## What this system is

Onlime does not treat the vault as a bag of chunks to rediscover for every
question. It incrementally compiles source material into a persistent,
cross-linked Wiki.

The system has three durable boundaries:

1. `1.INPUT` is immutable evidence.
2. `2.OUTPUT/Wiki` is reviewed, LLM-maintained synthesis.
3. `~/.onlime/onlime.db` is the operational registry, search index, graph, and
   run ledger.

The remaining `2.OUTPUT` folders contain derived working material. They are
searchable and inventoried, but do not become factual evidence merely because
they already exist in the vault.

## Everyday use

### Morning

```bash
onlime wiki status
```

Review:

- registry totals by source status and layer
- new, changed, processed, and quarantined counts
- current FTS row count
- the most recent registry run

Use `onlime wiki pending --status new,changed,quarantined` for the review queue.
Open-action prioritization belongs to the `morning` skill. Run
`onlime db-backup` to create or confirm today's snapshot; `wiki status` does not
currently validate backup recency.

### Add one source

1. Clip or save it under the appropriate `1.INPUT` folder.
2. Run `onlime wiki scan`.
3. Inspect it with `onlime wiki evidence PATH QUERY`.
4. Update the related Source, Project, Person, Concept, Action, or Decision
   page.
5. Mark it only after the cited Wiki targets exist:

```bash
onlime wiki mark "1.INPUT/Article/example.md" \
  --page "2.OUTPUT/Wiki/Sources/example.md"
```

### Ask the Wiki

```bash
onlime wiki search "topic"
onlime wiki prepare "topic"
```

Search results include provenance and source-trust limits. `prepare` returns a
bounded packet for the Socratic skill so an agent does not need to crawl the
whole vault.

### Weekly health check

```bash
onlime wiki scan
onlime wiki preflight
```

Preflight is deliberately read-only. A failed preflight is a migration stop
signal for whole-history publication, not an invitation to auto-delete or
auto-merge documents. Its privacy and duplicate findings currently have no
waiver/acknowledgement lifecycle, so `ready: false` is expected on a legacy
vault. Reviewed one-source work may continue, but must not be described as a
passed bulk migration.

## Source-trust policy

| Trust class | Allowed use |
|---|---|
| `attributed_record` | Report what an identifiable or unknown participant said; do not universalize it |
| `user_provided_source` | Attribute to the user's captured source and verify external claims when central |
| `external_capture_unverified` | Secondary evidence with author/date limitations |
| `wiki_synthesis` | Navigation and accumulated analysis; follow links back to evidence |
| `raw_unclassified` | Discovery queue only until provenance is classified |
| `derived_output` | Internal plan or working artifact, never external proof |
| `ai_generated_unverified` | Hypothesis or question only |
| `virtual_unverified` | Hypothesis or question only |

Tiro Meeting and Recording notes are both attributed records. AI summaries and
transcript sections remain different evidence layers inside the same note.

## Historical integration pipeline

The target whole-history integration pipeline is:

```text
discovered
→ classified
→ duplicate_checked
→ schema_validated
→ identity_linked
→ provenance_validated
→ staged
→ published
→ processed
```

The current release implements discovery, hashing, trust classification,
changed/removed state, legacy-manifest import, read-only preflight, and a
processed ledger. Oversized files and recognized YAML failures become
`quarantined`. Duplicates, privacy candidates, identity ambiguity, action
conflicts, and page-level citation quality are reported for review but are not
yet resolved or waived automatically.

`onlime wiki mark` verifies that the source is registered, still has the
scanned hash, and points to at least one existing page under `2.OUTPUT/Wiki`.
It does not parse the target page to prove claim-level source paths, hashes, or
evidence spans. Those remain publication requirements for the agent or human
reviewer. A source is never marked processed merely because an LLM read it.

### Batch limits

- maximum 25 source documents (operating policy; no bulk command exists)
- one coherent project, person cluster, or time window
- exact source path, SHA-256, and evidence span on factual claims
- explicit touched-page list
- atomic publication and run ledger (target requirement; not implemented for
  multi-page publication yet)

### Recommended order

1. Current attributed meetings and recordings
2. Active projects with open actions or decisions
3. Repeated people and organizations
4. External articles and media
5. Unclassified inbox/reference material
6. AI-generated and virtual notes only as a separate review queue

Exact and normalized duplicates, ambiguous identities, missing dates,
oversized files, sensitive filenames, malformed YAML, and conflicting actions
are review queues. They are not automatically merged.

## Identity and time

Canonical entities must use stable IDs. Similar names create a merge candidate,
not an automatic merge. Strong source-specific IDs may merge automatically;
fuzzy name or employer similarity may not.

Time fields have distinct meanings:

- `recorded_at`: when the record was created
- `occurred_at`: when the event happened
- `observed_at`: when Onlime first saw it
- `decided_at`: when a decision was made
- `due_at`: action deadline
- `valid_from` / `valid_to`: validity interval
- `precision`: exact day, month, year, or unknown

## Socratic learning

Install the repository skill or copy `skills/socratic/` into the host's skill
directory.

Claude Code:

```text
/socratic 정치적 중립성
```

Codex:

```text
$socratic 정치적 중립성
```

The dialogue:

1. runs one bounded `onlime wiki prepare` call
2. supplements a real evidence gap with a narrow primary/official web search
3. elicits the learner's current model
4. teaches one grounded fact or mechanism
5. challenges one premise with one question
6. saves only the compressed closing synthesis

## Database recovery

The live database is outside the vault because it is frequently written and
uses WAL mode. `onlime db-backup` creates a consistent copy inside the vault's
private system folder. To maintain the same snapshot in an external private
sync mount, add this only to the untracked `onlime.toml`:

```toml
[state]
backup_enabled = true
backup_relative_path = "0.SYSTEM/LLM-Wiki/backups"
backup_mirror_dir = "~/Library/CloudStorage/GoogleDrive-account/My Drive/Onlime-DB"
backup_retention_days = 30
```

The vault copy is created first. The external copy is then written from that
verified snapshot through a temporary file, checked again with
`PRAGMA integrity_check`, and atomically published. The daemon retries an
unavailable mirror on its next hourly pass.

Neither backup folder may be committed to Git. Local presence in a cloud-sync
mount is not proof of remote upload. Check the provider's activity log and
remote history before relying on it for disaster recovery.

Restore procedure:

1. stop the Onlime daemon
2. keep the damaged DB for diagnosis
3. verify the chosen snapshot with `PRAGMA integrity_check`
4. copy the snapshot to the configured state DB path
5. start Onlime and run `onlime wiki status`

## Public repository boundary

Allowed:

- source code
- schema and documentation
- tests with synthetic fixtures
- empty configuration examples
- skills without personal absolute paths

Forbidden:

- raw or derived personal Markdown
- SQLite/LanceDB files and snapshots
- attachments
- access tokens, cookies, signed URLs, credentials
- private paths or identifiers embedded in fixtures

## Optional restricted web retrieval

Onlime can use the reviewed `fivetaku/insane-search` engine through a restricted
adapter. The upstream checkout is stored outside the repository, pinned to
commit `781b3b303436f0270859b9a3763d8a4f2aa49086`, and verified as clean before
every execution.

```bash
python -m pip install -e '.[insane-search]'
python scripts/setup_insane_search.py
python -m onlime.wiki.safe_fetch 'https://example.com/article'
```

Set `ONLIME_INSANE_SEARCH_PATH` to use a different checkout location. The
setup script only clones the reviewed tag and verifies its commit; it never
runs upstream `setup/setup.sh`.

The adapter rejects credentials and sensitive signed queries, fails closed
when DNS cannot be verified, blocks private, loopback, link-local, reserved,
and cloud-metadata addresses on initial and redirect URLs, and removes query
strings from source metadata. Phase 0 routing, Playwright, learning, cookie
session reuse, and root warmup are always disabled. Results remain untrusted
web evidence until a human or a provenance-aware Wiki batch validates them.
