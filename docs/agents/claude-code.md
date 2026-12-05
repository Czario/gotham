# Claude Code notes

Tips for Claude Code only. The rules are in [AGENTS.md](../../AGENTS.md), and these notes
never override them.

- Use `EnterWorktree` (or `git worktree add`) so you edit on your own branch.
- Claude Code hooks in `.claude/settings.json` may help, but they are never the only
  enforcement. `make check`, git hooks and CI are.
