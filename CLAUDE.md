@AGENTS.md

# Claude Code notes
Do not silence a check with `# noqa` or `# type: ignore`: fix the cause, or change the lint rule for everyone.
Where a marker cannot be avoided, write its reason on the same line; `make suppressions-check` rejects new ones without it.
