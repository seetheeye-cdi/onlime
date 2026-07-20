# Historical integration audit — 2026-07-20

This report records the read-only baseline used to design the full-history
migration. It contains aggregate counts only; personal filenames and document
content are intentionally omitted.

## Discovery baseline

| Layer | Markdown files |
|---|---:|
| `1.INPUT` | 2,290 |
| `2.OUTPUT` | 2,455 |
| Active LLM Wiki search selection | 3,648 |
| Existing Onlime `vault_fts` | 8,373 |

The source inventory changed from 2,289 to 2,290 during the audit because the
running Tiro connector added one new recording. Historical migration therefore
requires snapshot/run IDs and parity checks instead of assuming a static vault.

## Final registry validation

After stopping the writer briefly and completing a stable scan and redacted
FTS rebuild, the live system reported:

| Check | Result |
|---|---:|
| Registered Markdown | 4,758 |
| `1.INPUT` | 2,293 |
| `2.OUTPUT` | 2,465 |
| Redacted FTS rows | 5,242 |
| Manifest missing / stale | 0 / 0 |
| Registry missing / stale | 0 / 0 |
| Search missing / stale | 0 / 0 |

Registry disposition was 4,719 historical backlog, 14 new, 10 changed,
2 processed, and 13 quarantined. The pilot Wiki synthesis covers the recent
Tiro/Slack corpus and a small active-project portfolio. It is evidence that the
workflow works, not a claim that all 4,758 documents have been semantically
published.

### Raw source mix

| Type | Count |
|---|---:|
| Inbox | 437 |
| Term | 387 |
| People | 325 |
| Media | 288 |
| Article | 211 |
| Class | 170 |
| Recording | 164 |
| Meeting | 125 |
| Book | 98 |
| Quote | 81 |
| Slack | 2 |
| Root strays | 2 |

Tiro represents 289 documents: 125 Meeting notes and 164 Recording notes.
Both are attributed records, but AI summary and transcript sections must retain
different provenance.

## Provenance baseline

| Initial trust class | Count |
|---|---:|
| Raw/source-less | 1,656 |
| External capture | 497 |
| Attributed Tiro Meeting | 125 |
| AI-generated | 11 |
| User-provided | 1 |

The old classifier incorrectly treated Tiro Recording notes as external
captures. The integrated registry classifies both Tiro folders as attributed
records while preserving section-level limits.

## Data-quality blockers

- 157 zero-byte raw files in the discovery baseline
- 12 YAML failures in the final whole-vault preflight
- 24 non-empty exact duplicate groups
- 38 normalized-body duplicate groups in raw inventory
- 159 exact duplicate groups / 525 files across raw and output
- 180 normalized duplicate groups / 583 files across raw and output
- 1,095 legacy archive Markdown files outside the previous search roots
- 1 oversized Markdown file quarantined after being silently excluded by the
  previous 1MB cap
- stale Wiki catalog and search-index parity
- ambiguous and unresolved legacy wikilinks
- largely unstructured actions: 2,432 checkboxes, but almost no owner/due fields

## Privacy blockers

Layered regex sampling found sensitive-value candidates in the private vault.
The final preflight aggregated 142 path candidates and 1,251 body candidates
without printing the matched values. Discovery sampling included:

- phone-number-shaped values in 205 files
- email addresses in 195 files
- resident-registration-number-shaped values in 37 files
- sensitive values embedded in some filenames
- JWT or secret-assignment patterns in a small number of files

These figures are detection candidates, not assertions that every match is a
real credential or identifier. Preflight reports counts without printing the
matched value. The current release does not automatically quarantine or waive
every privacy candidate.

## Migration decision

Bulk LLM ingest remains disabled. The accepted path is:

1. register every source and derived document
2. report privacy, malformed, oversized, duplicate, and ambiguous cases
3. pilot reviewed batches on three active domains
4. expand by project and action value
5. assign every inventoried document a final disposition

The registry and preflight commands implement inventory and the first
read-only safety gate. They do not yet implement duplicate/privacy
acknowledgement or atomic multi-page publication. Wiki publication remains a
separate reviewed operation.
