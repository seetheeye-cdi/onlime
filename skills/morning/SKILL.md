---
name: morning
description: Build a grounded morning briefing from the Onlime knowledge registry, open actions, recent sources, calendar context, and Wiki log.
---

# Morning

Run `onlime wiki status`, then inspect the current briefing and open-action
sources. Return:

1. today's top three outcomes
2. overdue or blocked actions
3. meetings requiring preparation
4. new sources worth reviewing
5. one item to defer

Do not infer owners or deadlines. Cite the source path for every action.
