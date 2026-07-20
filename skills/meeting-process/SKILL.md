---
name: meeting-process
description: Convert a meeting transcript into attributed decisions, actions, unresolved questions, and linked project/person context.
---

# Meeting process

Read a bounded transcript excerpt and distinguish it from any AI summary.
Extract:

- three-bullet summary
- decisions with alternatives and `decided_at`
- actions with owner, due date, status, and exact source
- unresolved questions
- canonical people, organizations, and projects

If a speaker, owner, or deadline is not explicit, leave it unknown. Never
universalize what an unidentified participant said.
