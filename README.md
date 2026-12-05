# tickster (`tkt`)

Token-efficient tools for agents (and humans) to view and manage developer
tracker data from the command line. The output is compact and structured so it
costs few tokens when handed to an LLM agent.

Today `tickster` covers **GitHub**: issues, pull requests, review queues, and
GitHub Project boards. Support for additional trackers (e.g. Linear, HappyFox)
is planned behind the same compact CLI.

## Why "token efficient"?

GitHub's own API (and the `gh` CLI) returns deeply nested JSON. Dropping a PR
timeline or an issue list straight into an LLM prompt burns thousands of tokens
on punctuation, URLs, and fields the model does not need — and the agent still
has to reason over raw events to figure out what matters. `tkt` does that
reasoning up front and emits a dense, one-row-per-ticket view instead. Four
design choices make it cheap to feed to an agent:

**1. History strings — a whole lifecycle in a few characters.** Every issue and
PR row carries a compact code where each character is one event and case shows
who acted (lowercase = you, UPPERCASE = others). A full open → changes-requested
→ fix → approve → merge cycle is just `oRfAM`. Consecutive duplicates collapse,
so ten review comments are a single `C`.

```
Repo              Issue   History     PR       Labels              State    Age      Last
owner/repo        #123    oCLxr       #456     bug,help wanted     open     15d      2d ago
owner/repo        #124    olc         --       enhancement         open     3d       1h ago
other/repo        #42     oClLCBx     #78      bug,stale           closed   45d      10d ago
```

That `oClLCBx` replaces what would be a page of JSON timeline objects. See the
[history string reference](doc/usage.md#history-strings) for the full legend.

**2. Only signal-bearing columns.** Each row shows just what drives a decision —
history, CI status (`green`/`red`/`pending`/`conflict`), state, age, last
activity, and the count of unresolved review threads — not the dozens of fields
the API hands back.

**3. Computed answers, not raw data.** `tkt review` tells you *what action you
owe each PR* (`review`, `re-review`, `hold`, `approved`) and how long it has been
waiting, instead of making you (or the agent) derive that from raw review events.

**4. Query and filter at the source.** Author, reviewer, label (with AND/OR, and `--not-label` to leave labels out),
repo, and board filters — plus stdin piping of refs — mean the agent fetches
exactly the slice it needs rather than pulling everything and filtering in the
model.

## Install

Tickster is managed with [uv](https://docs.astral.sh/uv/). Install the `tkt`
command globally as a uv tool:

```bash
uv tool install git+https://github.com/jpshackelford/tickster
```

Or from a local checkout:

```bash
git clone https://github.com/jpshackelford/tickster
cd tickster
uv tool install .
```

This puts `tkt` on your PATH (run `uv tool update-shell` once if your shell
can't find it yet). Python 3.12+ is required; uv fetches a suitable interpreter
automatically.

## Authentication

`tickster` reads a GitHub token from the environment (a local `.env` file is
loaded automatically):

```bash
export GITHUB_TOKEN=ghp_...        # required for GitHub access
export GIST_TOKEN=ghp_...          # optional; used for board state gists
```

## Usage

```bash
tkt issue list                     # list open issues
tkt pr list                        # list open pull requests
tkt pr list --repo owner/name --all-authors   # everyone's PRs, not only yours
tkt pr steps owner/repo#7          # which of review, CI, findings, re-review and the repo's report steps are pending
tkt pr show owner/repo#7           # one PR's timeline with comment and review text
tkt pr show owner/repo#7 --since-time 2026-11-05T10:00:00Z   # only events after a time
tkt issue show owner/repo#42       # one issue's timeline with comment text
tkt pr checks owner/repo#7 --short # failing checks: name, failing step, log URL
tkt pr checks owner/repo#7 --full  # same, plus each failing step's log
tkt issue list --all --created-since 14 --title   # what I filed in the last two weeks
tkt review                         # list PRs awaiting your review
tkt board status                   # show project board status
tkt repo add owner/name            # track a repo on a board
tkt snapshot list                  # list stored query snapshots
tkt --version
```

Run `tkt <command> --help` for the full set of options on each subcommand
(`issue`, `pr`, `review`, `board`, `repo`, `snapshot`).

## What changed since last run?

For agents (or humans) polling on a schedule, `tkt` can snapshot a query's
result and diff a later run against it. The output stays the same dense
table — new rows are marked `+`, changed rows `*`, vanished rows `-`, and
only the characters appended to each history string since the previous
snapshot are `[bracketed]`. See
[doc/usage.md#snapshots--diffs](doc/usage.md#snapshots--diffs) for the full
reference.

```bash
# hourly cron: diff against last hour, then overwrite "hourly"
tkt pr list    --board oh --watch hourly
tkt issue list --board oh --watch hourly
tkt review                 --watch hourly
```

Documentation:

- **[doc/usage.md](doc/usage.md)** — complete usage guide: every command and
  option, the [history string reference](doc/usage.md#history-strings),
  configuration, stdin piping, and environment variables. Upgrading from 0.x? See
  [Upgrading to 1.0](doc/usage.md#upgrading-to-10). Upgrading from 1.x (the
  renamed date flags)? See [Upgrading to 2.0](doc/usage.md#upgrading-to-20).
  [Recipes](doc/usage.md#recipes) has the date-window one-liners.
- **[doc/automation.md](doc/automation.md)** — a short recipe for scheduled jobs
  and agents: poll with `--diff`, act on each delta, then `tkt snapshot ack`; plus a
  level-triggered sweep, the norms each command reads, exit codes and known limits.
- **[doc/board.md](doc/board.md)** — full board reference: scopes, workflow
  columns, column assignment rules, YAML configuration, macros, and gist sync.

## Development

```bash
uv sync --extra dev                   # create .venv with dev dependencies
uv run pytest                         # run the test suite
uv run ruff check tickster tests           # lint
uv run ruff format --check tickster tests  # format check
uv run basedpyright tickster               # type check
```

CI (`.github/workflows/ci.yml`) runs lint, format check, type check, and tests
on every push and pull request. Releases are automated with
[release-please](https://github.com/googleapis/release-please) via
`.github/workflows/release-please.yml`; the version lives in `tickster/_version.py`.

An optional automated PR reviewer
(`.github/workflows/pr-review-by-openhands.yml`) runs when a PR is opened,
marked ready for review, or labelled `review-this`. It requires an `LLM_API_KEY`
repository secret.
