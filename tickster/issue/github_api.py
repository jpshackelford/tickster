"""GitHub API interactions for issue history."""

import logging
from collections.abc import Sequence

from tickster.board.github_api import (
    SEARCH_PAGE_SIZE,
    GitHubClient,
    fetch_search_page,
    get_github_token,
    get_github_username,
)
from tickster.connection_paging import ConnectionSpec, complete_connection
from tickster.issue.dependencies import DEPENDENCY_FIELDS, ISSUE_BLOCKED_BY, ISSUE_BLOCKING
from tickster.issue.models import IssueInfo, IssueListResult
from tickster.issue.sort import SORT_CAP, TooManyCandidatesError, sort_issues

logger = logging.getLogger(__name__)

ISSUE_TIMELINE = ConnectionSpec(
    type_name="Issue",
    field="timelineItems",
    args="""itemTypes: [
        ISSUE_COMMENT,
        LABELED_EVENT,
        CLOSED_EVENT,
        REOPENED_EVENT,
        ASSIGNED_EVENT,
        CROSS_REFERENCED_EVENT
    ]""",
    cap=500,
    selection="""            __typename
            ... on IssueComment {
                author { login }
                body
                createdAt
            }
            ... on LabeledEvent {
                actor { login }
                label { name }
                createdAt
            }
            ... on ClosedEvent {
                actor { login }
                createdAt
            }
            ... on ReopenedEvent {
                actor { login }
                createdAt
            }
            ... on AssignedEvent {
                actor { login }
                assignee {
                    ... on User { login }
                    ... on Bot { login }
                    ... on Mannequin { login }
                }
                createdAt
            }
            ... on CrossReferencedEvent {
                source {
                    __typename
                    ... on PullRequest {
                        number
                        repository { nameWithOwner }
                        state
                    }
                }
                actor { login }
                createdAt
            }""",
)
ISSUE_LABELS = ConnectionSpec(
    type_name="Issue",
    field="labels",
    selection="        name",
    cap=100,
    first=20,
)

# PRs whose closing keyword (Fixes/Closes/Resolves #N) names the issue. GitHub emits no
# timeline event for these, open or merged.
CLOSING_PRS_FIELD = """closedByPullRequestsReferences(first: 10, includeClosedPrs: true) {
        nodes {
            number
            state
            createdAt
            author { login }
            repository { nameWithOwner }
        }
    }"""

# GraphQL fragment for issue fields we need
ISSUE_FIELDS_FRAGMENT = f"""
fragment IssueFields on Issue {{
    id
    number
    title
    body
    state
    createdAt
    closedAt
    author {{ login }}
    repository {{ nameWithOwner }}
    {ISSUE_LABELS.fragment_field()}
    {ISSUE_TIMELINE.fragment_field()}
    {CLOSING_PRS_FIELD}
    {DEPENDENCY_FIELDS}
}}
"""


def complete_issue_connections(client: GitHubClient, issue_node: dict) -> None:
    """Page through timeline events, labels and dependencies past the first page."""
    complete_connection(client, issue_node, ISSUE_TIMELINE)
    complete_connection(client, issue_node, ISSUE_LABELS)
    complete_connection(client, issue_node, ISSUE_BLOCKED_BY)
    complete_connection(client, issue_node, ISSUE_BLOCKING)


class IssueClient:
    """Client for fetching issue data with timeline history."""

    def __init__(self, token: str | None = None):
        self.token = token or get_github_token()
        self._client = GitHubClient(self.token)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "IssueClient":
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def get_current_user(self) -> str:
        """Get the current authenticated user's login."""
        return get_github_username() or self._client.get_authenticated_user()

    def list_issues_by_author(
        self,
        author: str | None,
        repos: list[str] | None = None,
        states: list[str] | None = None,
        labels: list[str] | None = None,
        limit: int = 100,
        sort_by_activity: bool = False,
        date_qualifier: str | None = None,
        not_labels: list[str] | None = None,
        pr_filter: str | None = None,
        blocked_filter: str | None = None,
        sort: Sequence[str] | None = None,
    ) -> IssueListResult:
        """List issues by author, optionally filtered by repos, states, and labels.

        Args:
            author: GitHub username, "me" for current user, or None for any
                author (requires repos)
            repos: List of "owner/repo" strings to filter by
            states: List of states to include ("open", "closed")
            labels: List of label filters (comma-separated = OR, multiple args = AND)
            limit: Maximum number of issues to fetch
            sort_by_activity: If True, sort by last activity; else by created date
            date_qualifier: Optional GitHub search date qualifier
                (e.g. "created:>=2026-08-01")
            not_labels: Leave out issues that have any of these labels
            pr_filter: "no-pr" keeps issues with no linked PR, "has-pr" keeps issues
                with one (the definition behind the PR column)
            blocked_filter: "unblocked" keeps issues with no open blocker, "blocked"
                those with at least one (an unreadable blocker, "?", counts as open)
            sort: Sort keys (see ``tickster.issue.sort``). Fetches every match, sorts, then
                applies ``limit``; raises ``TooManyCandidatesError`` past ``SORT_CAP``

        Returns:
            IssueListResult with processed issue info
        """
        # Parse label filters
        and_labels, or_groups = parse_label_filters(labels or [])

        # GitHub search drops a positive label that is also excluded, so answer here
        excluded = {lbl.lower() for lbl in not_labels or []}
        if any(lbl.lower() in excluded for lbl in and_labels):
            return IssueListResult()

        if author == "me":
            author = self.get_current_user()
        reference_user = author or self.get_current_user()

        # Build search query (AND and excluded labels go in query, OR handled client-side)
        search_query = _build_search_query(
            author, repos, states, and_labels, date_qualifier, not_labels
        )

        return self._search_issues(
            search_query,
            reference_user,
            limit,
            or_groups=or_groups,
            sort_by_activity=sort_by_activity,
            excluded_labels=excluded,
            pr_filter=pr_filter,
            blocked_filter=blocked_filter,
            sort=sort,
        )

    def get_issues_by_ref(
        self,
        issue_refs: list[str],
        reference_user: str | None = None,
    ) -> IssueListResult:
        """Get specific issues by reference (owner/repo#number).

        Args:
            issue_refs: List of issue references like "owner/repo#123"
            reference_user: User for determining action case (default: current user)

        Returns:
            IssueListResult with processed issue info
        """
        if reference_user is None:
            reference_user = self.get_current_user()

        # Parse refs
        parsed = []
        for ref in issue_refs:
            if "#" not in ref:
                logger.warning(f"Invalid issue reference: {ref}")
                continue
            repo_part, num_part = ref.rsplit("#", 1)
            try:
                number = int(num_part)
                parsed.append((repo_part, number))
            except ValueError:
                logger.warning(f"Invalid issue number in reference: {ref}")
                continue

        if not parsed:
            return IssueListResult()

        # Batch query
        issues = self._fetch_issues_batched(parsed, reference_user)

        # Sort by created_at descending
        issues.sort(key=lambda i: i.created_at, reverse=True)

        return IssueListResult(issues=issues, total_count=len(issues))

    def _search_issues(
        self,
        search_query: str,
        reference_user: str,
        limit: int,
        or_groups: list[list[str]] | None = None,
        sort_by_activity: bool = False,
        excluded_labels: set[str] | None = None,
        pr_filter: str | None = None,
        blocked_filter: str | None = None,
        sort: Sequence[str] | None = None,
    ) -> IssueListResult:
        """Execute a search query and process results.

        ``excluded_labels`` (lowercase) is also enforced on the returned rows, before
        ``limit`` is applied, so the search cannot let an excluded issue through.
        ``pr_filter`` is applied client-side against ``IssueInfo.linked_pr`` and
        ``blocked_filter`` against ``IssueInfo.open_blockers``; with either, or with
        ``or_groups``, ``has_more`` comes from the scan and ``total_count`` is exact or
        ``None``, since ``issueCount`` counts unfiltered rows.
        With ``sort``, every match is fetched (up to ``SORT_CAP``) and sorted before
        ``limit`` is applied.
        """
        from tickster.issue.history import process_issue_data

        query = f"""
        {ISSUE_FIELDS_FRAGMENT}
        query($query: String!, $limit: Int!, $cursor: String) {{
            search(query: $query, type: ISSUE, first: $limit, after: $cursor) {{
                issueCount
                pageInfo {{
                    hasNextPage
                    endCursor
                }}
                nodes {{
                    ... on Issue {{
                        ...IssueFields
                    }}
                }}
            }}
        }}
        """

        all_issues: list[IssueInfo] = []
        cursor: str | None = None
        total_count = 0
        fetch_limit = SORT_CAP + 1 if sort else limit

        # If we have OR groups, we may need to fetch more and filter
        client_filtered = bool(or_groups or pr_filter or blocked_filter)
        fetch_multiplier = 2 if (or_groups or client_filtered) else 1
        page_size = SEARCH_PAGE_SIZE
        has_more_matches = False

        while len(all_issues) < fetch_limit:
            search_result, page_size = fetch_search_page(
                self._client,
                query,
                {"query": search_query, "cursor": cursor},
                min(page_size, (fetch_limit - len(all_issues)) * fetch_multiplier),
            )
            total_count = search_result["issueCount"]

            nodes = search_result["nodes"]
            for index, node in enumerate(nodes):
                if node:
                    # Skip PRs that might appear in search results
                    if node.get("__typename") == "PullRequest":
                        continue
                    complete_issue_connections(self._client, node)
                    issue_info = process_issue_data(node, reference_user)

                    if excluded_labels and excluded_labels & {
                        lbl.lower() for lbl in issue_info.labels
                    }:
                        continue

                    # Apply OR label filters client-side
                    if or_groups and not _matches_or_labels(issue_info.labels, or_groups):
                        continue

                    if pr_filter and (issue_info.linked_pr is not None) != (pr_filter == "has-pr"):
                        continue

                    if blocked_filter and bool(issue_info.open_blockers) != (
                        blocked_filter == "blocked"
                    ):
                        continue

                    all_issues.append(issue_info)
                    if len(all_issues) >= fetch_limit:
                        has_more_matches = index + 1 < len(nodes)
                        break

            page_info = search_result["pageInfo"]
            if not page_info["hasNextPage"] or len(all_issues) >= fetch_limit:
                has_more_matches = has_more_matches or page_info["hasNextPage"]
                break
            cursor = page_info["endCursor"]

        if sort:
            if len(all_issues) > SORT_CAP:
                raise TooManyCandidatesError
            ordered = sort_issues(all_issues, sort)
            return IssueListResult(
                issues=ordered[:limit],
                total_count=len(ordered),
                has_more=len(ordered) > limit,
                cursor=cursor,
            )

        if sort_by_activity:
            all_issues.sort(key=lambda i: i.last_activity, reverse=True)
        else:
            all_issues.sort(key=lambda i: i.created_at, reverse=True)

        return IssueListResult(
            issues=all_issues[:limit],
            total_count=(None if has_more_matches else len(all_issues))
            if client_filtered
            else total_count,
            has_more=has_more_matches if client_filtered else total_count > len(all_issues),
            cursor=cursor,
        )

    def _fetch_issues_batched(
        self,
        issue_refs: list[tuple[str, int]],
        reference_user: str,
        batch_size: int = 20,
    ) -> list[IssueInfo]:
        """Fetch issues in batches using aliased queries."""
        all_issues: list[IssueInfo] = []

        for i in range(0, len(issue_refs), batch_size):
            batch = issue_refs[i : i + batch_size]
            issues = self._fetch_issue_batch(batch, reference_user)
            all_issues.extend(issues)

        return all_issues

    def _fetch_issue_batch(
        self,
        issue_refs: list[tuple[str, int]],
        reference_user: str,
    ) -> list[IssueInfo]:
        """Fetch a single batch of issues."""
        from tickster.issue.history import process_issue_data

        if not issue_refs:
            return []

        # Build aliased query
        query_parts = [ISSUE_FIELDS_FRAGMENT]
        query_parts.append("query {")

        for idx, (repo, number) in enumerate(issue_refs):
            owner, name = repo.split("/", 1)
            alias = f"issue{idx}"
            query_parts.append(f"""
                {alias}: repository(owner: "{owner}", name: "{name}") {{
                    issue(number: {number}) {{
                        ...IssueFields
                    }}
                }}
            """)

        query_parts.append("}")
        query = "\n".join(query_parts)

        data = self._client.graphql(query, {}, tolerate_null_roots=True)

        issues: list[IssueInfo] = []
        for idx, (repo, number) in enumerate(issue_refs):
            alias = f"issue{idx}"
            repo_data = data.get(alias)
            if repo_data and repo_data.get("issue"):
                complete_issue_connections(self._client, repo_data["issue"])
                issue_info = process_issue_data(repo_data["issue"], reference_user)
                issues.append(issue_info)
            else:
                logger.warning(f"Issue not found: {repo}#{number}")

        return issues


def _build_search_query(
    author: str | None,
    repos: list[str] | None,
    states: list[str] | None,
    and_labels: list[str] | None,
    date_qualifier: str | None = None,
    not_labels: list[str] | None = None,
) -> str:
    """Build GitHub search query for issues. ``author=None`` means any author."""
    if author is None and not repos:
        raise ValueError("an any-author issue search must be scoped to repos")
    parts = ["is:issue"]
    if author is not None:
        parts.append(f"author:{author}")

    if repos:
        for repo in repos:
            parts.append(f"repo:{repo}")

    if states:
        states_set = {s.lower() for s in states}
        if states_set == {"open"}:
            parts.append("is:open")
        elif states_set == {"closed"}:
            parts.append("is:closed")
        # If both or neither, no filter needed

    if and_labels:
        for label in and_labels:
            if " " in label:
                parts.append(f'label:"{label}"')
            else:
                parts.append(f"label:{label}")

    for label in not_labels or []:
        parts.append(f'-label:"{label}"')

    if date_qualifier:
        parts.append(date_qualifier)

    return " ".join(parts)


def parse_label_filters(label_args: list[str]) -> tuple[list[str], list[list[str]]]:
    """Parse label arguments into AND labels and OR label groups.

    Args:
        label_args: List of label arguments (e.g., ["bug", "stale,wontfix", "urgent"])

    Returns:
        Tuple of (and_labels, or_groups):
        - and_labels: Labels that must all be present
        - or_groups: Groups where at least one label must be present

    Example:
        parse_label_filters(["bug", "stale,wontfix", "urgent"])
        -> (["bug", "urgent"], [["stale", "wontfix"]])

        Meaning: must have "bug" AND "urgent" AND (stale OR wontfix)
    """
    and_labels = []
    or_groups = []

    for arg in label_args:
        if "," in arg:
            or_groups.append([label.strip() for label in arg.split(",")])
        else:
            and_labels.append(arg.strip())

    return and_labels, or_groups


def _matches_or_labels(issue_labels: list[str], or_groups: list[list[str]]) -> bool:
    """Check if issue labels match all OR groups.

    Each OR group must have at least one matching label.
    """
    issue_labels_lower = {lbl.lower() for lbl in issue_labels}

    for or_group in or_groups:
        group_lower = {lbl.lower() for lbl in or_group}
        if not issue_labels_lower & group_lower:
            return False

    return True
