# AGENTS.md

Guidance for AI agents working in this repository. See `CLAUDE.md` for the
full project overview, commands, architecture and configuration notes.

## PR review workflow

Sourcery reviews pull requests in this repository. After opening or pushing to
a pull request, wait for the `Sourcery review` check to finish, read its
summary, and follow the `<agent_instructions>` in it. If no `Sourcery review`
check appears within **5 minutes**, or the check appears but has not finished
within **10 minutes**, carry on without it and note in the PR that the review
did not complete.

## Keeping rules in sync

The same guidance applies to Claude Code, which loads `CLAUDE.md`. When a
new agent-facing rule is added here, mirror it into `CLAUDE.md` so every
agent receives it.
