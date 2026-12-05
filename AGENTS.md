# Agent instructions

This repo uses the agent-skills convention. Repo-local skills live in
[`.openhands/skills/<name>/SKILL.md`](.openhands/skills/) and should be
discovered and followed on demand.

## Build / test / lint

```bash
uv sync --extra dev                   # install
uv run pytest -q                      # tests
uv run ruff check tickster tests           # lint
uv run ruff format --check tickster tests  # format
uv run basedpyright tickster               # type check
```

CI (`.github/workflows/ci.yml`) runs all four on every PR; all must be clean.

## Required workflows

- **Before code review on any PR:** follow
  [`.openhands/skills/manual-test/SKILL.md`](.openhands/skills/manual-test/SKILL.md)
  and post the resulting report as a PR comment. Re-run after any
  review-driven behavior change.

## Conventions

- Report headers and markers are machine-checked through `.agents/tickster.toml`.
- Attribution: any comment, issue, or PR body an agent posts must include
  _"created by an AI agent (OpenHands) on behalf of @jpshackelford"_.
- Never push directly to `main`. Open a PR. The one exception: `WORKLOG.md`.
  Commits to it go straight to `main`, never through a PR, and are typed
  `chore(worklog):`. A `docs` type would appear in the release changelog.
- The orchestrator and its workers read `.agents/resources/`. Scope is set with
  labels: work only on issues labelled `ready`, and never on ones labelled `hold`.
- Keep this file short. Add new procedures as skills under
  `.openhands/skills/`, not as prose here.
