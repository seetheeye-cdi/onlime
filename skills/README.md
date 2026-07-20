# Onlime skills

These skills are portable Markdown assets. They contain no personal vault path
or credential.

Claude Code project installation:

```bash
mkdir -p /path/to/vault/.claude/skills
cp -R skills/* /path/to/vault/.claude/skills/
```

Codex personal installation for Socratic:

```bash
mkdir -p ~/.codex/skills
cp -R skills/socratic ~/.codex/skills/
```

The commands assume the `onlime` CLI is installed and its `vault.root`
configuration points at the active Obsidian vault.
