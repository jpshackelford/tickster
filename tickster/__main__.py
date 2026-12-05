"""tickster (tkt) command-line entry point.

Token-efficient tools for agents to view and manage GitHub issues, pull
requests, and project boards.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Sequence
from typing import Any

from dotenv import find_dotenv, load_dotenv
from rich.console import Console

from tickster.date_window import (
    FIELD_FLAG_KINDS,
    ISSUE_DATE_FIELDS,
    PR_DATE_FIELDS,
    REVIEW_DATE_FIELDS,
    field_flag,
    field_flag_dest,
)
from tickster.pr.steps import MARK_DONE, MARK_NA
from tickster.show.delta import BRIEF_BODY, EVENTS_BRIEF, EVENTS_FULL, EVENTS_MODES, EVENTS_NONE
from tickster.show.models import DEFAULT_MAX_BODY

# Search from the working directory; the default searches from this file's
# install location, which ignores the user's cwd.
load_dotenv(find_dotenv(usecwd=True))

console = Console()


ISSUE_LIST_EPILOG = """\
Examples (the command first, the question it answers after it):
  tkt issue list --all --created-since 14 --no-pr --title  Which issues did I file in the last 2 weeks, open or closed, that no PR links to?
  tkt issue list --all --created-since 14 --has-pr --title  Which issues did I file in the last 2 weeks, open or closed, that a PR already links to?
  tkt issue list --all --updated-since 7 --title  Which of my issues, open or closed, changed in the last week?
  tkt issue list --repo octocat/hello-world --all-authors --format json  Every open issue in a repo, any author, as one JSON document?
--all includes closed issues. Without it (or --closed), only open issues are listed.

Which issues can I start now? (the labels are yours; the rank order is [labels] rank):
  tkt issue list --all-authors -l ready --not-label hold --unblocked --no-pr \\
    --sort rank,blocking,number --limit 2 --format json
The waiting list (open_blockers names what each issue waits on):
  tkt issue list --all-authors -l ready --blocked --format json
"""


def _issue_sort_keys(text: str) -> tuple[str, ...]:
    from tickster.issue.sort import parse_sort

    try:
        return parse_sort(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from e


def _join_reversed_sort_keys(argv: Sequence[str]) -> list[str]:
    """Turn `--sort -created` into `--sort=-created`; argparse reads a bare `-created` as a flag."""
    out: list[str] = []
    args = iter(argv)
    for arg in args:
        if arg == "--sort":
            value = next(args, None)
            if value is None:
                out.append(arg)
            elif value.startswith("-") and not value.startswith("--"):
                out.append(f"--sort={value}")
            else:
                out.extend([arg, value])
        else:
            out.append(arg)
    return out


class _RemovedFlag(argparse.Action):
    """Hidden stub for a removed flag: exits 2 with a pointer to the replacement.

    ``message`` gets the typed value (None for a bare flag) and returns the error text.
    """

    def __init__(
        self,
        option_strings: Sequence[str],
        message: Callable[[str | None], str],
        **_kwargs: Any,
    ) -> None:
        self.message = message
        super().__init__(
            option_strings,
            dest=argparse.SUPPRESS,
            default=argparse.SUPPRESS,
            nargs="?",
            help=argparse.SUPPRESS,
        )

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,  # noqa: ARG002
        values: Any,
        option_string: str | None = None,  # noqa: ARG002
    ) -> None:
        parser.error(self.message(values))


def _or_list(items: Sequence[str]) -> str:
    return items[-1] if len(items) == 1 else f"{', '.join(items[:-1])} or {items[-1]}"


def _add_removed_date_flag_stubs(parser: argparse.ArgumentParser, fields: Sequence[str]) -> None:
    """Make the pre-2.0 ``--since/--after/--before/--date-field`` fail fast with a pointer.

    Without ``nargs="?"`` a bare flag or ``--since=14`` would get argparse's own error,
    so the stubs take an optional value and always report ours.
    """
    plain = [f for f in fields if f != "merged"]
    for kind, placeholder in (("since", "N"), ("after", "D"), ("before", "D")):
        replacements = _or_list([f"{field_flag(f, kind)} {placeholder}" for f in plain])
        if "merged" in fields:
            replacements += f" ({field_flag('merged', kind)} {placeholder} on pr list and review)"
        text = f"--{kind} was removed: use {replacements}"
        parser.add_argument(f"--{kind}", action=_RemovedFlag, message=lambda _v, text=text: text)

    def date_field_message(value: str | None) -> str:
        field = value if value is not None and value in fields else "created"
        return (
            "--date-field was removed: put the field in the flag name, "
            f"for example {field_flag(field, 'since')} N"
        )

    parser.add_argument("--date-field", action=_RemovedFlag, message=date_field_message)


def _add_field_date_args(
    parser: argparse.ArgumentParser, fields: Sequence[str], *, noun: str
) -> None:
    """Add --{field}-since/-after/-before flags that name the date they filter."""
    group = parser.add_argument_group(
        "Date filters by field",
        "Each flag names the date it filters on. Use one field per query.",
    )
    for field in fields:
        group.add_argument(
            field_flag(field, "since"),
            dest=field_flag_dest(field, "since"),
            type=int,
            metavar="DAYS",
            help=f"Only {noun} {field} since the start of the UTC day N days ago (0 = today)",
        )
        group.add_argument(
            field_flag(field, "after"),
            dest=field_flag_dest(field, "after"),
            metavar="YYYY-MM-DD",
            help=f"Only {noun} {field} on/after this UTC date (inclusive)",
        )
        group.add_argument(
            field_flag(field, "before"),
            dest=field_flag_dest(field, "before"),
            metavar="YYYY-MM-DD",
            help=f"Only {noun} {field} on/before this UTC date (inclusive)",
        )


def _field_date_values(args: argparse.Namespace, fields: Sequence[str]) -> dict[str, Any]:
    return {
        dest: getattr(args, dest)
        for field in fields
        for kind in FIELD_FLAG_KINDS
        for dest in (field_flag_dest(field, kind),)
    }


EXIT_BROKEN_PIPE = 141


def _raise_broken_pipe(_console: Console) -> None:
    raise BrokenPipeError


# Rich would end the process with exit 1 on a closed pipe; main() turns this into 141.
Console.on_broken_pipe = _raise_broken_pipe  # pyright: ignore[reportAttributeAccessIssue]


def main(argv: list[str] | None = None) -> int:
    """Main entry point for the CLI; a closed stdout (``| head``) ends quietly.

    Args:
        argv: Command line arguments (defaults to sys.argv[1:])

    Returns:
        Exit code
    """
    try:
        code = _run(argv)
        sys.stdout.flush()
        return code
    except BrokenPipeError:
        # Point stdout at devnull so the flush at interpreter exit can't fail again.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return EXIT_BROKEN_PIPE


def _run(argv: list[str] | None = None) -> int:
    """Parse arguments and dispatch the command.

    Args:
        argv: Command line arguments (defaults to sys.argv[1:])

    Returns:
        Exit code
    """
    from tickster._version import get_full_version_string

    # Handle --version before argparse (argparse requires subcommand otherwise)
    args_to_check = argv if argv is not None else sys.argv[1:]
    if "--version" in args_to_check or "-V" in args_to_check:
        print(get_full_version_string())
        return 0

    parser = argparse.ArgumentParser(
        prog="tkt",
        description=(
            "tickster (tkt) - token-efficient tools for viewing and managing "
            "GitHub issues, pull requests, and project boards"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Examples:
  tkt issue list                        List open issues
  tkt issue list --all --created-since 14 --no-pr --title  Issues I filed in the last 2 weeks with no PR (--all adds closed ones)
  tkt pr list                           List open pull requests
  tkt review                            List PRs awaiting review
  tkt board status                      Show project board status
  tkt repo add owner/name               Track a repo on a board
""",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    board_parser = subparsers.add_parser(
        "board",
        help="Manage GitHub Project board for tracking development workflow",
    )
    board_subparsers = board_parser.add_subparsers(dest="board_command", required=True)

    # board list
    board_subparsers.add_parser(
        "list",
        help="List all configured boards",
    )

    # board init
    board_init_parser = board_subparsers.add_parser(
        "init",
        help="Initialize or configure a GitHub Project board",
    )
    board_init_group = board_init_parser.add_mutually_exclusive_group()
    board_init_group.add_argument(
        "--create",
        metavar="NAME",
        help="Create a new project with this name",
    )
    board_init_group.add_argument(
        "--project-id",
        help="Configure existing project by GraphQL ID (PVT_xxx)",
    )
    board_init_group.add_argument(
        "--project-number",
        type=int,
        help="Configure existing user project by number",
    )
    board_init_parser.add_argument(
        "--board",
        metavar="NAME",
        help="Name for this board in config (default: slugified project name)",
    )
    board_init_parser.add_argument(
        "--scope",
        choices=["user", "project"],
        help="Board scope: 'user' (default) or 'project' for project-scoped boards",
    )
    board_init_parser.add_argument(
        "--overview",
        metavar="URL",
        help="URL of overview item (required for project-scoped boards)",
    )
    board_init_parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="Show what would be done without making changes",
    )

    # board scan
    board_scan_parser = board_subparsers.add_parser(
        "scan",
        help="Scan repos for issues/PRs and add to board",
    )
    board_scan_parser.add_argument(
        "--repos",
        help="Comma-separated list of repos to scan (default: watched repos)",
    )
    board_scan_parser.add_argument(
        "--user",
        metavar="USERNAME",
        help="Scan all repos owned by this user (auto-discovers repos with activity)",
    )
    board_scan_parser.add_argument(
        "--org",
        metavar="ORGNAME",
        help="Scan all repos in this organization (auto-discovers repos with activity)",
    )
    board_scan_parser.add_argument(
        "--updated-since",
        dest="updated_since",
        type=_non_negative_int,
        metavar="DAYS",
        help="Only include items updated in the last N days (UTC day boundary; 0 = today)",
    )
    board_scan_parser.add_argument(
        "--since",
        action=_RemovedFlag,
        message=lambda _v: "--since was removed: use --updated-since DAYS",
    )
    board_scan_parser.add_argument(
        "--board",
        metavar="NAME",
        help="Board to use (default: default board)",
    )
    board_scan_parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="Show what would be done without making changes",
    )
    board_scan_parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Show detailed output",
    )

    # board sync
    board_sync_parser = board_subparsers.add_parser(
        "sync",
        help="Sync board with GitHub state (incremental update)",
    )
    board_sync_parser.add_argument(
        "--full",
        action="store_true",
        help="Force full reconciliation of all items",
    )
    board_sync_parser.add_argument(
        "--board",
        metavar="NAME",
        help="Board to use (default: default board)",
    )
    board_sync_parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="Show what would be done without making changes",
    )
    board_sync_parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Show detailed output",
    )

    # board status
    board_status_parser = board_subparsers.add_parser(
        "status",
        help="Show current board status",
    )
    board_status_parser.add_argument(
        "--board",
        metavar="NAME",
        help="Board to use (default: default board)",
    )
    board_status_parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Show items in each column",
    )
    board_status_parser.add_argument(
        "--attention",
        "-a",
        action="store_true",
        help="Only show items needing attention",
    )
    board_status_parser.add_argument(
        "--json",
        action="store_true",
        help="Output as JSON",
    )

    # board config
    board_config_parser = board_subparsers.add_parser(
        "config",
        help="View and manage board configuration",
    )
    board_config_parser.add_argument(
        "action",
        nargs="?",
        choices=["repos", "set", "default"],
        help="Action: repos (add/remove), set (key value), default (set default board)",
    )
    board_config_parser.add_argument(
        "key",
        nargs="?",
        help="For repos: add/remove; for set: config key; for default: board name",
    )
    board_config_parser.add_argument(
        "value",
        nargs="?",
        help="For repos: owner/repo; for set: value",
    )
    board_config_parser.add_argument(
        "--board",
        metavar="NAME",
        help="Board to configure (default: default board)",
    )
    board_config_parser.add_argument(
        "--show-defaults",
        action="store_true",
        help="Show configuration with defaults",
    )

    # board apply
    board_apply_parser = board_subparsers.add_parser(
        "apply",
        help="Apply a YAML board configuration",
    )
    board_apply_parser.add_argument(
        "--config",
        "-c",
        dest="config_file",
        help="Path to YAML config file (default: $TKT_HOME/boards/agent-workflow.yaml)",
    )
    board_apply_parser.add_argument(
        "--template",
        "-t",
        help="Use built-in template instead of file",
    )
    board_apply_parser.add_argument(
        "--board",
        metavar="NAME",
        help="Board to apply to (default: default board)",
    )
    board_apply_parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="Show what would be done without making changes",
    )
    board_apply_parser.add_argument(
        "--prune",
        action="store_true",
        help="Remove columns not in config",
    )

    # board templates
    board_subparsers.add_parser(
        "templates",
        help="List available built-in templates",
    )

    # board macros
    board_subparsers.add_parser(
        "macros",
        help="List available macros for rule conditions",
    )

    # board add-item
    board_add_item_parser = board_subparsers.add_parser(
        "add-item",
        help="Manually add issues/PRs to the board",
    )
    board_add_item_parser.add_argument(
        "item_refs",
        nargs="+",
        metavar="ITEM",
        help="Item reference(s): URL, owner/repo#123, repo#123, or #123",
    )
    board_add_item_parser.add_argument(
        "--column",
        metavar="NAME",
        help="Target column (default: determined by rules)",
    )
    board_add_item_parser.add_argument(
        "--board",
        metavar="NAME",
        help="Board to use (default: default board)",
    )
    board_add_item_parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="Show what would be done without making changes",
    )

    # board sync-config (separate from board sync which syncs items)
    board_sync_config_parser = board_subparsers.add_parser(
        "sync-config",
        help="Sync board configuration with GitHub Gist",
    )
    board_sync_config_parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="Show what would be done without making changes",
    )

    # board rename
    board_rename_parser = board_subparsers.add_parser(
        "rename",
        help="Rename a board",
    )
    board_rename_parser.add_argument(
        "old_name",
        metavar="OLD_NAME",
        help="Current board name",
    )
    board_rename_parser.add_argument(
        "new_name",
        metavar="NEW_NAME",
        help="New board name",
    )

    # board rm/delete
    board_delete_parser = board_subparsers.add_parser(
        "rm",
        aliases=["delete"],
        help="Delete a board",
    )
    board_delete_parser.add_argument(
        "name",
        metavar="NAME",
        help="Board name to delete",
    )

    # pr command
    pr_parser = subparsers.add_parser(
        "pr",
        help="PR history visualization and repo management",
    )
    pr_subparsers = pr_parser.add_subparsers(dest="pr_command", required=True)

    # pr list
    pr_list_parser = pr_subparsers.add_parser(
        "list",
        help="List PRs with history visualization",
        description="List PRs with history visualization. "
        "Accepts PR references as arguments or piped via stdin (one per line). "
        "Both owner/repo#number and GitHub PR URLs are supported.",
    )
    pr_list_parser.add_argument(
        "pr_refs",
        nargs="*",
        metavar="OWNER/REPO#NUM",
        help="Specific PR references (owner/repo#number or GitHub PR URL). "
        "Can also be piped via stdin, one per line.",
    )
    pr_author_group = pr_list_parser.add_mutually_exclusive_group()
    pr_author_group.add_argument(
        "--author",
        "-a",
        metavar="USER",
        help="Filter by PR author (use 'me' for current user; default: current user)",
    )
    pr_author_group.add_argument(
        "--all-authors",
        dest="all_authors",
        action="store_true",
        help="List PRs by every author in the repos from --repo or the board "
        "(requires repos; not with --reviewer or explicit refs)",
    )
    pr_list_parser.add_argument(
        "--reviewer",
        "-r",
        metavar="USER",
        help="Filter by requested reviewer (use 'me' for current user)",
    )
    pr_list_parser.add_argument(
        "--repo",
        dest="repos",
        action="append",
        metavar="OWNER/REPO",
        help="Filter by repo (can be specified multiple times)",
    )
    pr_list_parser.add_argument(
        "--all",
        "-A",
        dest="all_states",
        action="store_true",
        help="Show all states (open, merged, closed)",
    )
    pr_list_parser.add_argument(
        "--open",
        "-O",
        dest="include_open",
        action="store_true",
        help="Show open PRs (default if no state flags given)",
    )
    pr_list_parser.add_argument(
        "--merged",
        "-M",
        dest="include_merged",
        action="store_true",
        help="Show merged PRs",
    )
    pr_list_parser.add_argument(
        "--closed",
        "-C",
        dest="include_closed",
        action="store_true",
        help="Show closed (unmerged) PRs",
    )
    pr_list_parser.add_argument(
        "--board",
        "-b",
        dest="board_name",
        metavar="NAME",
        help="Use repos from specified board (implies using board repos)",
    )
    pr_list_parser.add_argument(
        "--limit",
        "-n",
        type=int,
        default=100,
        help="Maximum number of PRs to show (default: 100)",
    )
    pr_list_parser.add_argument(
        "--title",
        "-t",
        dest="show_title",
        action="store_true",
        help="Show PR titles",
    )
    pr_list_parser.add_argument(
        "--graph",
        "-g",
        dest="show_graph",
        action="store_true",
        help="Show weekly merge/age graph (only works with --merged)",
    )
    pr_list_parser.add_argument(
        "--detail",
        dest="show_detail",
        action="store_true",
        help="Add Head, Review and Merge columns (head commit, review decision, merge state)",
    )
    pr_list_parser.add_argument(
        "--reviewers",
        dest="show_reviewers",
        action="store_true",
        help="Add a Reviewers column: a count per reviewer state (✓ approved, ✗ changes, "
        "• waiting, ↻ re-review requested, ! needs re-request)",
    )
    pr_list_parser.add_argument(
        "--reviewer-names",
        dest="reviewer_names",
        action="store_true",
        help="Like --reviewers, but name each reviewer",
    )
    pr_list_parser.add_argument(
        "--steps",
        dest="show_steps",
        action="store_true",
        help="Add a Steps column, one character per step (review, CI, findings, re-review, "
        f"manual test, test findings, retest): UPPER needed, lower waiting, {MARK_DONE} done, "
        f"{MARK_NA} n/a, ? unknown, - not configured. Only the table column: snapshots and --format json always "
        "record the statuses; with --diff / --watch, --steps also reports step moves in the table",
    )
    _add_removed_date_flag_stubs(pr_list_parser, PR_DATE_FIELDS)
    _add_field_date_args(pr_list_parser, PR_DATE_FIELDS, noun="PRs")
    _add_snapshot_flags(pr_list_parser)
    _add_diff_evidence_flags(pr_list_parser)
    pr_list_parser.set_defaults(list_parser=pr_list_parser)

    # pr show
    pr_show_parser = pr_subparsers.add_parser(
        "show",
        help="Show one PR's timeline with comment and review text",
        description="Show one PR: a header (state, CI, head, mergeability, reviewers, "
        "linked issues, reports) and its timeline, oldest first, with the text of "
        "comments, reviews and review threads.",
    )
    pr_show_parser.add_argument(
        "ref",
        metavar="OWNER/REPO#NUM",
        help="PR reference (owner/repo#number or GitHub PR URL)",
    )
    _add_show_args(pr_show_parser)

    # pr checks
    pr_checks_parser = pr_subparsers.add_parser(
        "checks",
        help="Show failing checks for a PR",
        description="Show the failing checks on a PR's head commit. Exactly one of "
        "--short or --full is required.",
    )
    pr_checks_parser.add_argument(
        "ref",
        metavar="OWNER/REPO#NUM",
        help="PR reference (owner/repo#number or GitHub PR URL)",
    )
    pr_checks_parser.set_defaults(checks_parser=pr_checks_parser)
    checks_mode = pr_checks_parser.add_mutually_exclusive_group(required=True)
    checks_mode.add_argument(
        "--short",
        dest="checks_mode",
        action="store_const",
        const="short",
        help="One line per failing check: name, failing step, log URL",
    )
    checks_mode.add_argument(
        "--full",
        dest="checks_mode",
        action="store_const",
        const="full",
        help="Per failing check: name, failing step, and the step's log",
    )
    pr_checks_parser.add_argument(
        "--tail",
        type=_non_negative_int,
        default=None,
        metavar="N",
        help="With --full, keep only the last N log lines per check (default: 100, 0 = all)",
    )

    # pr steps
    pr_steps_parser = pr_subparsers.add_parser(
        "steps",
        help="Show which follow-up steps a PR still needs, and why",
        description="For each PR, say whether review, CI, review findings, re-review and "
        "the steps of each [reports] entry in the repo's norms (manual test, test findings, "
        "retest) are needed, waiting, done, n/a, not configured or unknown, with the "
        "evidence for each.",
    )
    pr_steps_parser.add_argument(
        "refs",
        nargs="+",
        metavar="OWNER/REPO#NUM",
        help="PR reference (owner/repo#number or GitHub PR URL)",
    )
    pr_steps_parser.add_argument(
        "--format",
        dest="output_format",
        choices=["text", "json"],
        default="text",
        help="Output format (default: text)",
    )
    pr_steps_parser.add_argument(
        "--explain",
        action="store_true",
        help="Add why each rule fired: the settings used and the facts compared",
    )

    # pr changes
    pr_changes_parser = pr_subparsers.add_parser(
        "changes",
        help="Show what changed in a PR since a commit, and whether it matters",
        description="List the commits and files between --since-sha and the PR's head, "
        "and report whether the change is significant. Settings not given as flags come "
        "from [commits] in the repo's .agents/tickster.toml.",
    )
    pr_changes_parser.add_argument(
        "ref",
        metavar="OWNER/REPO#NUM",
        help="PR reference (owner/repo#number or GitHub PR URL)",
    )
    pr_changes_parser.add_argument(
        "--since-sha",
        dest="since_sha",
        required=True,
        metavar="SHA",
        help="Commit SHA (7-40 hex characters) to compare from, for example the commit a "
        "test report was posted against; branches and tags are rejected",
    )
    pr_changes_parser.add_argument(
        "--since",
        action=_RemovedFlag,
        message=lambda _v: "--since was removed on pr changes: use --since-sha SHA",
    )
    pr_changes_parser.add_argument(
        "--format",
        dest="output_format",
        choices=["text", "json"],
        default="text",
        help="Output format (default: text)",
    )
    pr_changes_parser.add_argument(
        "--ignore-path",
        dest="ignore_paths",
        action="append",
        default=[],
        metavar="GLOB",
        help="Ignore changed files matching GLOB (repeatable; * stays in a segment, "
        "** crosses segments). Replaces [commits] ignore_paths from the repo's norms file",
    )
    pr_changes_parser.add_argument(
        "--min-changed-lines",
        type=_non_negative_int,
        default=None,
        metavar="N",
        help="After ignoring paths, changes below N added+deleted lines are not significant. "
        "Replaces [commits] min_changed_lines from the repo's norms file (0 included)",
    )
    pr_changes_parser.add_argument(
        "--explain",
        action="store_true",
        help="Print where each setting (ignore_paths, min_changed_lines) came from",
    )

    # review command - reviewer's view of PR queue
    review_parser = subparsers.add_parser(
        "review",
        help="Show PRs needing your review attention",
        description="Show PRs from a reviewer's perspective. "
        "Default shows only PRs that need your review action.",
    )
    review_parser.add_argument(
        "--all",
        "-A",
        dest="all_reviews",
        action="store_true",
        help="Include approved and hold PRs (default: only actionable)",
    )
    review_parser.add_argument(
        "--reviewer",
        "-r",
        metavar="USER",
        help="Show review queue for specified user (default: current user)",
    )
    review_parser.add_argument(
        "--author",
        metavar="USER",
        help="Filter by PR author",
    )
    review_parser.add_argument(
        "--exclude-author",
        "-X",
        dest="exclude_authors",
        metavar="USERS",
        help="Comma-separated list of authors to exclude (e.g., dependabot[bot],renovate[bot])",
    )
    review_parser.add_argument(
        "--repo",
        dest="repos",
        action="append",
        metavar="OWNER/REPO",
        help="Filter by repo (can be specified multiple times)",
    )
    review_parser.add_argument(
        "--board",
        "-b",
        dest="board_name",
        metavar="NAME",
        help="Use repos from specified board",
    )
    review_parser.add_argument(
        "--limit",
        "-n",
        type=int,
        default=100,
        help="Maximum number of PRs to show (default: 100)",
    )
    review_parser.add_argument(
        "--title",
        "-t",
        dest="show_title",
        action="store_true",
        help="Show PR titles",
    )
    review_parser.add_argument(
        "--merged",
        "-M",
        dest="include_merged",
        action="store_true",
        help="Show merged PRs you've reviewed",
    )
    review_parser.add_argument(
        "--closed",
        "-C",
        dest="include_closed",
        action="store_true",
        help="Show closed (unmerged) PRs you've reviewed",
    )
    _add_removed_date_flag_stubs(review_parser, REVIEW_DATE_FIELDS)
    _add_field_date_args(review_parser, REVIEW_DATE_FIELDS, noun="PRs")
    _add_snapshot_flags(review_parser)

    # issue command - issue history visualization
    issue_parser = subparsers.add_parser(
        "issue",
        help="Issue history visualization",
    )
    issue_subparsers = issue_parser.add_subparsers(dest="issue_command", required=True)

    # issue list
    issue_list_parser = issue_subparsers.add_parser(
        "list",
        help="List issues with history visualization",
        description="List issues with history visualization. "
        "Default shows issues created by you; --all-authors shows everyone's. "
        "--no-pr / --has-pr keep issues without / with a linked PR. "
        "--unblocked / --blocked keep issues without / with an open blocker. "
        "Accepts issue references as arguments (owner/repo#number).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=ISSUE_LIST_EPILOG,
    )
    issue_list_parser.add_argument(
        "issue_refs",
        nargs="*",
        metavar="OWNER/REPO#NUM",
        help="Specific issue references (owner/repo#number)",
    )
    issue_author_group = issue_list_parser.add_mutually_exclusive_group()
    issue_author_group.add_argument(
        "--author",
        "-a",
        metavar="USER",
        help="Filter by issue author (default: current user)",
    )
    issue_author_group.add_argument(
        "--all-authors",
        dest="all_authors",
        action="store_true",
        help="List issues by every author in the repos from --repo or the board "
        "(requires repos; not with explicit refs)",
    )
    issue_list_parser.add_argument(
        "--repo",
        dest="repos",
        action="append",
        metavar="OWNER/REPO",
        help="Filter by repo (can be specified multiple times)",
    )
    issue_list_parser.add_argument(
        "--board",
        "-b",
        dest="board_name",
        metavar="NAME",
        help="Use repos from specified board",
    )
    issue_list_parser.add_argument(
        "--label",
        "-l",
        dest="labels",
        action="append",
        metavar="LABEL",
        help="Filter by label. Repeat for AND, use comma for OR: "
        "-l bug -l urgent (AND), -l bug,stale (OR)",
    )
    issue_list_parser.add_argument(
        "--not-label",
        dest="not_labels",
        action="append",
        metavar="LABEL",
        help="Leave out issues that have this label (case-insensitive). Repeat to leave out "
        "issues with any of several labels; commas are not special. Not with explicit refs",
    )
    issue_pr_group = issue_list_parser.add_mutually_exclusive_group()
    issue_pr_group.add_argument(
        "--no-pr",
        dest="pr_filter",
        action="store_const",
        const="no-pr",
        help="Only issues with no linked PR (the PR column shows `--`). Linked = a PR "
        "closes or mentions the issue, in any state. "
        "Closed issues are included only with --closed or --all. Not with explicit refs",
    )
    issue_pr_group.add_argument(
        "--has-pr",
        dest="pr_filter",
        action="store_const",
        const="has-pr",
        help="Only issues with at least one linked PR (a PR closes or mentions the issue), "
        "in any PR state. Not with explicit refs",
    )
    issue_blocked_group = issue_list_parser.add_mutually_exclusive_group()
    issue_blocked_group.add_argument(
        "--unblocked",
        dest="blocked_filter",
        action="store_const",
        const="unblocked",
        help="Only issues with no open blocker (closed blockers do not count). "
        "Not with explicit refs",
    )
    issue_blocked_group.add_argument(
        "--blocked",
        dest="blocked_filter",
        action="store_const",
        const="blocked",
        help="Only issues with at least one open blocker; one you cannot read counts as open. "
        "Not with explicit refs",
    )
    issue_list_parser.add_argument(
        "--open",
        "-O",
        dest="include_open",
        action="store_true",
        help="Show open issues (default if no state flags given)",
    )
    issue_list_parser.add_argument(
        "--closed",
        "-C",
        dest="include_closed",
        action="store_true",
        help="Show closed issues",
    )
    issue_list_parser.add_argument(
        "--all",
        "-A",
        dest="all_states",
        action="store_true",
        help="Include closed issues as well as open ones. Without --all, --open or "
        "--closed, only open issues are listed",
    )
    issue_list_parser.add_argument(
        "--limit",
        "-n",
        type=int,
        default=100,
        help="Maximum number of issues to show (default: 100)",
    )
    issue_list_parser.add_argument(
        "--title",
        "-t",
        dest="show_title",
        action="store_true",
        help="Show issue titles",
    )
    issue_list_parser.add_argument(
        "--deps",
        dest="show_deps",
        action="store_true",
        help="Add Blocked by (open blockers) and Blocks (open issues this one blocks) columns. "
        "Only the table: snapshots and --format json always record the dependency facts",
    )
    issue_sort_group = issue_list_parser.add_mutually_exclusive_group()
    issue_sort_group.add_argument(
        "--activity",
        "-s",
        dest="sort_by_activity",
        action="store_true",
        help="Sort by recent activity instead of creation date",
    )
    issue_sort_group.add_argument(
        "--sort",
        dest="sort",
        type=_issue_sort_keys,
        metavar="KEY[,KEY...]",
        help="Sort by number, created, updated, blocking or rank (the repo's [labels] rank "
        "order); prefix a key with - to reverse it; later keys break ties, then number. "
        "Fetches every match (at most 500), sorts, then applies --limit. Not with --activity",
    )
    _add_removed_date_flag_stubs(issue_list_parser, ISSUE_DATE_FIELDS)
    _add_field_date_args(issue_list_parser, ISSUE_DATE_FIELDS, noun="issues")
    _add_snapshot_flags(issue_list_parser)

    # issue show
    issue_show_parser = issue_subparsers.add_parser(
        "show",
        help="Show one issue's timeline with comment text",
        description="Show one issue: a header (state, labels, assignees, linked PRs) and "
        "its timeline, oldest first, with the text of comments.",
    )
    issue_show_parser.add_argument(
        "ref",
        metavar="OWNER/REPO#NUM",
        help="Issue reference (owner/repo#number or GitHub issue URL)",
    )
    _add_show_args(issue_show_parser)

    # snapshot command - manage saved query snapshots and diff them
    snapshot_parser = subparsers.add_parser(
        "snapshot",
        help="Manage query snapshots and diff them",
        description=(
            "Save, inspect, delete, and diff `tkt pr list` / `tkt issue list` "
            "/ `tkt review` query snapshots stored under $TKT_HOME/snapshots/ (default ~/.tkt). "
            "Use with --snapshot / --diff / --watch on the list commands."
        ),
    )
    snapshot_subparsers = snapshot_parser.add_subparsers(dest="snapshot_command", required=True)

    snapshot_list_parser = snapshot_subparsers.add_parser("list", help="List stored snapshots")
    snapshot_list_parser.add_argument(
        "--kind",
        choices=["pr", "issue", "review"],
        help="Only list snapshots of this kind",
    )

    snapshot_show_parser = snapshot_subparsers.add_parser("show", help="Dump a stored snapshot")
    snapshot_show_parser.add_argument(
        "ref", metavar="KIND/NAME", help="Snapshot ref, e.g. pr/hourly"
    )
    snapshot_show_parser.add_argument(
        "--format",
        dest="output_format",
        choices=["table", "json"],
        default="table",
        help="Output format (default: table)",
    )

    snapshot_rm_parser = snapshot_subparsers.add_parser(
        "rm", help="Delete one or more stored snapshots"
    )
    snapshot_rm_parser.add_argument(
        "refs", nargs="+", metavar="KIND/NAME", help="Snapshot refs to delete"
    )

    snapshot_ack_parser = snapshot_subparsers.add_parser(
        "ack",
        help="Commit the baseline staged by --diff NAME",
        description=(
            "Replace the baseline KIND/NAME with the pending result that the last "
            "`--diff NAME` staged, then delete the pending file. Exits 1 when "
            "nothing is pending."
        ),
    )
    snapshot_ack_parser.add_argument("ref", metavar="KIND/NAME", help="Snapshot ref to commit")

    snapshot_diff_parser = snapshot_subparsers.add_parser("diff", help="Diff two stored snapshots")
    snapshot_diff_parser.add_argument(
        "prev_ref", metavar="PREV", help="Baseline snapshot ref (kind/name)"
    )
    snapshot_diff_parser.add_argument(
        "curr_ref", metavar="CURR", help="Current snapshot ref (kind/name)"
    )
    snapshot_diff_parser.add_argument(
        "--all",
        dest="show_unchanged",
        action="store_true",
        help="Include unchanged rows (default: only added/changed/removed)",
    )
    snapshot_diff_parser.add_argument(
        "--format",
        dest="output_format",
        choices=["table", "json"],
        default="table",
        help="Output format (default: table)",
    )
    snapshot_diff_parser.add_argument(
        "--detail",
        dest="show_detail",
        action="store_true",
        help="PR snapshots: add Head, Review and Merge columns",
    )

    # repo command
    repo_parser = subparsers.add_parser(
        "repo",
        help="Manage watched repositories",
    )
    repo_subparsers = repo_parser.add_subparsers(dest="repo_command", required=True)

    # repo add
    repo_add_parser = repo_subparsers.add_parser(
        "add",
        help="Add repos to a board",
    )
    repo_add_parser.add_argument(
        "repos",
        nargs="+",
        metavar="OWNER/REPO",
        help="Repos to add",
    )
    repo_add_parser.add_argument(
        "--board",
        "-b",
        dest="board_name",
        metavar="NAME",
        help="Board to add repos to (creates if doesn't exist)",
    )
    repo_add_parser.add_argument(
        "--set-default",
        "-d",
        action="store_true",
        help="Set this board as the default",
    )

    # repo remove
    repo_remove_parser = repo_subparsers.add_parser(
        "remove",
        help="Remove repos from a board",
    )
    repo_remove_parser.add_argument(
        "repos",
        nargs="+",
        metavar="OWNER/REPO",
        help="Repos to remove",
    )
    repo_remove_parser.add_argument(
        "--board",
        "-b",
        dest="board_name",
        metavar="NAME",
        help="Board to remove repos from (default: default board)",
    )

    # repo list
    repo_list_parser = repo_subparsers.add_parser(
        "list",
        help="List repos in a board",
    )
    repo_list_parser.add_argument(
        "--board",
        "-b",
        dest="board_name",
        metavar="NAME",
        help="Board to list repos from (default: default board)",
    )
    repo_list_parser.add_argument(
        "--all",
        "-a",
        dest="all_boards",
        action="store_true",
        help="Show repos from all boards",
    )

    # norms command
    norms_parser = subparsers.add_parser(
        "norms",
        help="Manage a repo's .agents/tickster.toml conventions file",
    )
    norms_subparsers = norms_parser.add_subparsers(dest="norms_command", required=True)

    norms_init_parser = norms_subparsers.add_parser(
        "init",
        help="Write .agents/tickster.toml at the root of the current git work tree",
    )
    norms_init_parser.add_argument(
        "--from",
        dest="source",
        metavar="SOURCE",
        help=(
            "Copy another file instead of the neutral template: github:owner/repo[/path], "
            "a git URL (https, ssh, git, file or scp-style), or a local file/directory"
        ),
    )
    norms_init_parser.add_argument(
        "--ref", metavar="REF", help="Branch, tag or commit to read (github: and git URL sources)"
    )
    norms_init_parser.add_argument(
        "--path",
        metavar="PATH",
        help="File within a git URL source (default: .agents/tickster.toml)",
    )
    norms_init_parser.add_argument(
        "--force", action="store_true", help="Overwrite an existing file"
    )

    norms_check_parser = norms_subparsers.add_parser(
        "check", help="Validate a norms file: schema, types, unknown keys, regexes"
    )
    norms_check_parser.add_argument(
        "path",
        nargs="?",
        metavar="PATH",
        help="File or directory (default: ./.agents/tickster.toml)",
    )
    norms_check_parser.add_argument(
        "--repo", metavar="OWNER/NAME", help="Check the file on this repo's default branch instead"
    )
    norms_check_parser.add_argument(
        "--strict", action="store_true", help="Treat unknown keys as errors"
    )

    norms_show_parser = norms_subparsers.add_parser(
        "show", help="Show the settings in effect for a repo and where they come from"
    )
    norms_show_parser.add_argument("--repo", required=True, metavar="OWNER/NAME")

    norms_upgrade_parser = norms_subparsers.add_parser(
        "upgrade", help="Print a norms file migrated to the current schema"
    )
    norms_upgrade_parser.add_argument(
        "path",
        nargs="?",
        metavar="PATH",
        help="File or directory (default: ./.agents/tickster.toml)",
    )
    norms_upgrade_parser.add_argument(
        "--write", action="store_true", help="Write the migrated file instead of printing it"
    )

    args = parser.parse_args(_join_reversed_sort_keys(sys.argv[1:] if argv is None else argv))
    _validate_snapshot_args(parser, args)
    _validate_checks_args(args)
    _validate_diff_evidence_args(args)

    # Handle board command
    if args.command == "board":
        from tickster.board.cli import (
            cmd_add_item,
            cmd_apply,
            cmd_config,
            cmd_delete,
            cmd_init,
            cmd_list,
            cmd_macros,
            cmd_rename,
            cmd_scan,
            cmd_status,
            cmd_sync,
            cmd_sync_config,
            cmd_templates,
        )

        if args.board_command == "list":
            return cmd_list()

        if args.board_command == "init":
            return cmd_init(
                create_name=args.create,
                project_id=args.project_id,
                project_number=args.project_number,
                board_name=args.board,
                scope=args.scope,
                overview=args.overview,
                dry_run=args.dry_run,
            )

        if args.board_command == "scan":
            repos = args.repos.split(",") if args.repos else None
            return cmd_scan(
                repos=repos,
                scan_user=args.user,
                scan_org=args.org,
                since_days=args.updated_since,
                board_name=args.board,
                dry_run=args.dry_run,
                verbose=args.verbose,
            )

        if args.board_command == "sync":
            return cmd_sync(
                full=args.full,
                board_name=args.board,
                dry_run=args.dry_run,
                verbose=args.verbose,
            )

        if args.board_command == "sync-config":
            return cmd_sync_config(
                dry_run=args.dry_run,
            )

        if args.board_command == "status":
            return cmd_status(
                board_name=args.board,
                verbose=args.verbose,
                attention=args.attention,
                json_output=args.json,
            )

        if args.board_command == "config":
            return cmd_config(
                action=args.action,
                key=args.key,
                value=args.value,
                board_name=args.board,
                show_defaults=args.show_defaults,
            )

        if args.board_command == "apply":
            return cmd_apply(
                config_file=args.config_file,
                template=args.template,
                board_name=args.board,
                dry_run=args.dry_run,
                prune=args.prune,
            )

        if args.board_command == "templates":
            return cmd_templates()

        if args.board_command == "macros":
            return cmd_macros()

        if args.board_command == "add-item":
            return cmd_add_item(
                item_refs=args.item_refs,
                column=args.column,
                board_name=args.board,
                dry_run=args.dry_run,
            )

        if args.board_command == "rename":
            return cmd_rename(args.old_name, args.new_name)

        if args.board_command in ("rm", "delete"):
            return cmd_delete(args.name)

    # Handle pr command
    if args.command == "pr":
        from tickster.pr.cli import cmd_changes as pr_cmd_changes
        from tickster.pr.cli import cmd_checks as pr_cmd_checks
        from tickster.pr.cli import cmd_list as pr_cmd_list
        from tickster.pr.cli import cmd_steps as pr_cmd_steps
        from tickster.pr.cli.checks_cmd import DEFAULT_TAIL

        if args.pr_command == "show":
            from tickster.show.cli import cmd_show

            return cmd_show(kind="pr", **_show_kwargs(args))

        if args.pr_command == "changes":
            return pr_cmd_changes(
                ref=args.ref,
                since=args.since_sha,
                output_format=args.output_format,
                ignore_paths=args.ignore_paths,
                min_changed_lines=args.min_changed_lines,
                explain=args.explain,
            )

        if args.pr_command == "checks":
            tail = DEFAULT_TAIL if args.tail is None else args.tail
            return pr_cmd_checks(ref=args.ref, mode=args.checks_mode, tail=tail)

        if args.pr_command == "steps":
            return pr_cmd_steps(
                refs=args.refs, output_format=args.output_format, explain=args.explain
            )

        if args.pr_command == "list":
            # Build states list based on flags
            # --all trumps everything, otherwise explicit flags determine states
            # If no state flags given, default to open only
            if args.all_states:
                states = ["open", "merged", "closed"]
            else:
                states = []
                if args.include_open:
                    states.append("open")
                if args.include_merged:
                    states.append("merged")
                if args.include_closed:
                    states.append("closed")
                # Default to open if no state flags specified
                if not states:
                    states = ["open"]

            # Collect PR refs from command line args
            pr_refs = list(args.pr_refs) if args.pr_refs else []

            # Read PR URLs from stdin if piped
            if not sys.stdin.isatty():
                pr_refs.extend(_read_pr_refs_from_stdin())

            return pr_cmd_list(
                author=args.author,
                all_authors=args.all_authors,
                reviewer=args.reviewer,
                repos=args.repos,
                pr_refs=pr_refs if pr_refs else None,
                states=states,
                board_name=args.board_name,
                limit=args.limit,
                show_title=args.show_title,
                show_graph=args.show_graph,
                show_detail=args.show_detail,
                show_reviewers=args.show_reviewers,
                reviewer_names=args.reviewer_names,
                show_steps=args.show_steps,
                snapshot_name=_resolve_snapshot_name(args.snapshot_name),
                diff_name=args.diff_name,
                watch_name=args.watch_name,
                output_format=args.output_format,
                diff_show_unchanged=args.diff_show_unchanged,
                diff_force=args.diff_force,
                diff_resolve=args.diff_resolve,
                exit_code=args.exit_code,
                events=args.events or EVENTS_BRIEF,
                max_body=args.max_body,
                field_dates=_field_date_values(args, PR_DATE_FIELDS),
            )

    # Handle review command
    if args.command == "review":
        from tickster.review.cli import cmd_list as review_cmd_list

        # Build states list based on flags
        # If --merged or --closed specified, use those; otherwise default to open
        review_states: list[str] = []
        if args.include_merged:
            review_states.append("merged")
        if args.include_closed:
            review_states.append("closed")
        # If no historical flags, default to open
        if not review_states:
            review_states.append("open")

        # Parse exclude_authors from comma-separated string
        exclude_authors: list[str] | None = None
        if args.exclude_authors:
            exclude_authors = [a.strip() for a in args.exclude_authors.split(",") if a.strip()]

        return review_cmd_list(
            all_reviews=args.all_reviews,
            reviewer=args.reviewer,
            author=args.author,
            exclude_authors=exclude_authors,
            repos=args.repos,
            board_name=args.board_name,
            limit=args.limit,
            show_title=args.show_title,
            states=review_states,
            snapshot_name=_resolve_snapshot_name(args.snapshot_name),
            diff_name=args.diff_name,
            watch_name=args.watch_name,
            output_format=args.output_format,
            diff_show_unchanged=args.diff_show_unchanged,
            diff_force=args.diff_force,
            diff_resolve=args.diff_resolve,
            exit_code=args.exit_code,
            field_dates=_field_date_values(args, REVIEW_DATE_FIELDS),
        )

    # Handle issue command
    if args.command == "issue":
        from tickster.issue.cli import cmd_list as issue_cmd_list

        if args.issue_command == "show":
            from tickster.show.cli import cmd_show

            return cmd_show(kind="issue", **_show_kwargs(args))

        if args.issue_command == "list":
            # Build states list based on flags
            issue_states: list[str] | None = None
            if args.all_states:
                issue_states = ["open", "closed"]
            elif args.include_open or args.include_closed:
                issue_states = []
                if args.include_open:
                    issue_states.append("open")
                if args.include_closed:
                    issue_states.append("closed")

            # Read from stdin if no refs provided and stdin has data
            issue_refs = args.issue_refs
            if not issue_refs and not sys.stdin.isatty():
                issue_refs = _read_issue_refs_from_stdin()

            return issue_cmd_list(
                author=args.author,
                all_authors=args.all_authors,
                repos=args.repos,
                issue_refs=issue_refs if issue_refs else None,
                states=issue_states,
                labels=args.labels,
                not_labels=args.not_labels,
                pr_filter=args.pr_filter,
                blocked_filter=args.blocked_filter,
                board_name=args.board_name,
                limit=args.limit,
                show_title=args.show_title,
                show_deps=args.show_deps,
                sort_by_activity=args.sort_by_activity,
                sort=args.sort,
                snapshot_name=_resolve_snapshot_name(args.snapshot_name),
                diff_name=args.diff_name,
                watch_name=args.watch_name,
                output_format=args.output_format,
                diff_show_unchanged=args.diff_show_unchanged,
                diff_force=args.diff_force,
                diff_resolve=args.diff_resolve,
                exit_code=args.exit_code,
                field_dates=_field_date_values(args, ISSUE_DATE_FIELDS),
            )

    # Handle snapshot command
    if args.command == "snapshot":
        from tickster.snapshot.cli import (
            cmd_ack as snapshot_cmd_ack,
        )
        from tickster.snapshot.cli import (
            cmd_diff as snapshot_cmd_diff,
        )
        from tickster.snapshot.cli import (
            cmd_list as snapshot_cmd_list,
        )
        from tickster.snapshot.cli import (
            cmd_rm as snapshot_cmd_rm,
        )
        from tickster.snapshot.cli import (
            cmd_show as snapshot_cmd_show,
        )

        if args.snapshot_command == "list":
            return snapshot_cmd_list(kind=args.kind)
        if args.snapshot_command == "show":
            return snapshot_cmd_show(args.ref, output_format=args.output_format)
        if args.snapshot_command == "rm":
            return snapshot_cmd_rm(args.refs)
        if args.snapshot_command == "ack":
            return snapshot_cmd_ack(args.ref)
        if args.snapshot_command == "diff":
            return snapshot_cmd_diff(
                args.prev_ref,
                args.curr_ref,
                show_unchanged=args.show_unchanged,
                output_format=args.output_format,
                detail=args.show_detail,
            )

    # Handle repo command
    if args.command == "repo":
        from tickster.repo.cli import cmd_add, cmd_remove
        from tickster.repo.cli import cmd_list as repo_cmd_list

        if args.repo_command == "add":
            return cmd_add(
                args.repos,
                board_name=args.board_name,
                set_default=args.set_default,
            )

        if args.repo_command == "remove":
            return cmd_remove(
                args.repos,
                board_name=args.board_name,
            )

        if args.repo_command == "list":
            return repo_cmd_list(
                board_name=args.board_name,
                all_boards=args.all_boards,
            )

    # Handle norms command
    if args.command == "norms":
        from tickster.norms.cli import cmd_check, cmd_init, cmd_show, cmd_upgrade

        if args.norms_command == "init":
            return cmd_init(source=args.source, ref=args.ref, path=args.path, force=args.force)
        if args.norms_command == "check":
            return cmd_check(args.path, repo=args.repo, strict=args.strict)
        if args.norms_command == "show":
            return cmd_show(args.repo)
        if args.norms_command == "upgrade":
            return cmd_upgrade(args.path, write=args.write)

    return 0


def _add_snapshot_flags(parser) -> None:
    """Attach the shared --snapshot / --diff / --watch / --diff-* flags.

    Shared by `pr list`, `issue list`, and `review` so the three commands
    speak the same snapshot UX. See tickster/snapshot/integration.py for the
    mutual-exclusion rules (--watch == --diff + --snapshot).
    """
    group = parser.add_argument_group("snapshots")
    group.add_argument(
        "--snapshot",
        dest="snapshot_name",
        nargs="?",
        const="__auto__",
        default=None,
        metavar="NAME",
        help=(
            "Save the result as a snapshot. With NAME, overwrites that "
            "snapshot; without NAME, auto-timestamps."
        ),
    )
    group.add_argument(
        "--diff",
        dest="diff_name",
        metavar="NAME",
        help=(
            "Diff the result against snapshot NAME. Leaves NAME as it is and stages "
            "the result; `tkt snapshot ack KIND/NAME` makes it the new baseline."
        ),
    )
    group.add_argument(
        "--watch",
        dest="watch_name",
        metavar="NAME",
        help="Shortcut: --diff NAME --snapshot NAME (one-shot hourly idiom).",
    )
    group.add_argument(
        "--format",
        dest="output_format",
        choices=["table", "json"],
        default="table",
        help=(
            "Output format (default: table). json prints one document on stdout and "
            "nothing else: schema, filters, total_count, has_more and items (one row "
            "per issue or PR), or the diff with --diff / --watch."
        ),
    )
    group.add_argument(
        "--diff-include-unchanged",
        dest="diff_show_unchanged",
        action="store_true",
        help="Include unchanged rows in the diff view (default: only changes).",
    )
    group.add_argument(
        "--diff-force",
        dest="diff_force",
        action="store_true",
        help="Proceed with --diff/--watch even if snapshot scope doesn't match the current query.",
    )
    group.add_argument(
        "--diff-resolve",
        dest="diff_resolve",
        action="store_true",
        help=(
            "Look up each gone (-) row and say why (closed, merged, still open, not found) "
            "instead of guessing. Costs one batched GitHub query per 20 gone rows."
        ),
    )
    group.add_argument(
        "--exit-code",
        dest="exit_code",
        action="store_true",
        help=(
            "With --diff / --watch, exit 10 when any row was added, changed or removed, "
            "and 0 when nothing changed (like git diff --exit-code). Errors still exit 1 or 2."
        ),
    )


def _add_diff_evidence_flags(parser) -> None:
    """Attach `--events` / `--max-body`: how much `pr list --diff --format json` carries per row."""
    group = parser.add_argument_group("diff evidence (with --diff / --watch and --format json)")
    group.add_argument(
        "--events",
        dest="events",
        choices=EVENTS_MODES,
        default=None,
        help=(
            "Each added or changed PR's new timeline events (events_since): brief (default) "
            f"cuts each body at {BRIEF_BODY} characters, full keeps whole bodies, none omits "
            "events_since and fetches no timeline"
        ),
    )
    group.add_argument(
        "--max-body",
        dest="max_body",
        type=_positive_int,
        default=None,
        metavar="N",
        help=f"With --events brief, cut event bodies at N characters (default: {BRIEF_BODY})",
    )


def _validate_diff_evidence_args(args: argparse.Namespace) -> None:
    """Reject `--events` / `--max-body` outside a JSON diff, and `--max-body` without brief."""
    parser = getattr(args, "list_parser", None)
    if parser is None:
        return
    if args.events is None and args.max_body is None:
        return
    flag = "--events" if args.events is not None else "--max-body"
    if args.diff_name is None and args.watch_name is None:
        parser.error(f"{flag} needs --diff or --watch")
    if args.output_format != "json":
        parser.error(f"{flag} needs --format json")
    if args.max_body is not None and args.events in (EVENTS_FULL, EVENTS_NONE):
        parser.error(f"--max-body only applies to --events brief, not --events {args.events}")


def _validate_snapshot_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Validate --snapshot/--diff/--watch mutex, routing errors through parser.error.

    Mirrors `SnapshotPlan.from_args` so library callers still get a usable
    ValueError, while CLI callers get argparse's standard error framing
    (program name, usage line, exit code 2) instead of a Python traceback.
    """
    if getattr(args, "exit_code", False) and (
        getattr(args, "watch_name", None) is None and getattr(args, "diff_name", None) is None
    ):
        parser.error("--exit-code needs --diff or --watch")
    if getattr(args, "watch_name", None) is None:
        return
    if getattr(args, "snapshot_name", None) is not None or (
        getattr(args, "diff_name", None) is not None
    ):
        parser.error("--watch cannot be combined with --snapshot or --diff")


class _RemovedShowSince(argparse.Action):
    """Hidden stub: fail at parse time, before any GitHub call, and name the replacement."""

    def __call__(self, parser, namespace, values, option_string=None):  # noqa: ARG002
        parser.error("--since was removed on show: use --since-time TS")


def _add_show_args(parser: argparse.ArgumentParser) -> None:
    """Attach the options `pr show` and `issue show` share."""
    parser.add_argument(
        "--since-time",
        dest="since_time",
        metavar="TS",
        help="Only events after this ISO-8601 time (a date or a time with no zone is UTC)",
    )
    parser.add_argument(
        "--since",
        nargs="?",
        action=_RemovedShowSince,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--max-body",
        dest="max_body",
        type=_non_negative_int,
        default=DEFAULT_MAX_BODY,
        metavar="N",
        help=f"Keep the first N characters of each comment or review body; N counts the body "
        f"only, the '…(K more chars)' suffix is extra (default: {DEFAULT_MAX_BODY}, "
        "0 = no trimming)",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=["text", "json"],
        default="text",
        help="Output format (default: text)",
    )


def _show_kwargs(args: argparse.Namespace) -> dict:
    return {
        "ref": args.ref,
        "since_time": args.since_time,
        "max_body": args.max_body,
        "output_format": args.output_format,
    }


def _positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return n


def _non_negative_int(value: str) -> int:
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return n


def _validate_checks_args(args: argparse.Namespace) -> None:
    """Reject `tkt pr checks --short --tail N`: --tail only applies to --full."""
    is_short_checks = getattr(args, "pr_command", None) == "checks" and args.checks_mode == "short"
    if is_short_checks and args.tail is not None:
        args.checks_parser.error("--tail can only be used with --full")


def _resolve_snapshot_name(name: str | None) -> str | None:
    """Translate the sentinel from `--snapshot` with no value to an auto name."""
    if name is None:
        return None
    if name == "__auto__":
        from tickster.snapshot.store import auto_timestamp_name

        return auto_timestamp_name()
    return name


def _read_refs_from_stdin(item_type: str) -> list[str]:
    """Read GitHub refs from stdin, converting URLs to owner/repo#number format.

    Args:
        item_type: 'pull' for PRs or 'issues' for issues (used in URL pattern matching)

    Accepts both formats:
    - GitHub URLs: https://github.com/owner/repo/{item_type}/123
    - Direct refs: owner/repo#123

    Returns:
        List of references in owner/repo#number format
    """
    import re

    refs = []
    pattern = rf"https://github\.com/([^/]+/[^/]+)/{item_type}/(\d+)"

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue

        # Check if it's a GitHub URL
        if line.startswith("https://github.com/"):
            match = re.match(pattern, line)
            if match:
                repo_slug = match.group(1)
                number = match.group(2)
                refs.append(f"{repo_slug}#{number}")
            else:
                console.print(f"[yellow]Warning: Skipping invalid URL: {line}[/]")
        else:
            # Assume it's already in owner/repo#number format
            refs.append(line)

    return refs


def _read_pr_refs_from_stdin() -> list[str]:
    """Read PR references from stdin.

    Wrapper for _read_refs_from_stdin('pull') for backward compatibility.
    """
    return _read_refs_from_stdin("pull")


def _read_issue_refs_from_stdin() -> list[str]:
    """Read issue references from stdin.

    Wrapper for _read_refs_from_stdin('issues') for backward compatibility.
    """
    return _read_refs_from_stdin("issues")


if __name__ == "__main__":
    sys.exit(main())
