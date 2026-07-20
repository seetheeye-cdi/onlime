---
name: wiki-lint
description: Audit Wiki and historical-integration health without mutating sources or automatically merging ambiguous records.
---

# Wiki lint

Run `onlime wiki preflight`. Review:

- inventory and search parity
- oversized or malformed documents
- exact and normalized duplicates
- privacy candidates
- unresolved or ambiguous links
- source-less claims
- stale downstream pages
- conflicting actions and decisions

Write fixes only after inspecting evidence. Quarantine ambiguity rather than
auto-merging or deleting.
