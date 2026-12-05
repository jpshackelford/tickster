"""GitHub API interactions for review queue."""

import logging
from dataclasses import dataclass, field
from datetime import datetime

from tickster.board.github_api import (
    SEARCH_PAGE_SIZE,
    GitHubClient,
    fetch_search_page,
    get_github_token,
    get_github_username,
)
from tickster.connection_paging import is_truncated
from tickster.norms.store import get_repo_norms
from tickster.pr.github_api import PR_FIELDS_FRAGMENT, complete_pr_connections
from tickster.pr.history import (
    _count_unresolved_threads,
    _determine_ci_status,
    _extract_timeline_events,
    _find_last_activity,
    _history_events,
    _history_text,
    _parse_datetime,
)
from tickster.pr.reviewers import build_reviewers
from tickster.review.models import ReviewInfo, ReviewStatus
from tickster.review.status import compute_review_status

logger = logging.getLogger(__name__)


@dataclass
class ReviewListResult:
    """Result of a review queue query."""

    reviews: list[ReviewInfo] = field(default_factory=list)
    total_count: int | None = 0  # matching PRs before --limit; None = a source was cut off
    has_more: bool = False
    action_count: int = 0  # PRs needing action


class ReviewClient:
    """Client for fetching PR data from reviewer's perspective."""

    _cut_off = False  # a search in `list_reviews` stopped at `limit` with rows left

    def __init__(self, token: str | None = None):
        self.token = token or get_github_token()
        self._client = GitHubClient(self.token)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "ReviewClient":
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def get_current_user(self) -> str:
        """Get the current authenticated user's login."""
        return get_github_username() or self._client.get_authenticated_user()

    def list_reviews(
        self,
        reviewer: str | None = None,
        repos: list[str] | None = None,
        author: str | None = None,
        exclude_authors: list[str] | None = None,
        limit: int = 100,
        include_all: bool = False,
        states: list[str] | None = None,
        date_qualifier: str | None = None,
    ) -> ReviewListResult:
        """List PRs from reviewer's perspective.

        Combines PRs from two queries:
        1. PRs where reviewer is requested (pending reviews)
        2. PRs reviewer has reviewed (for re-review/hold/approved detection)

        Args:
            reviewer: GitHub username (default: current user)
            repos: List of "owner/repo" strings to filter by
            author: Filter by PR author
            exclude_authors: List of authors to exclude (e.g., dependabot[bot])
            limit: Maximum number of PRs to fetch
            include_all: If True, include all PRs; if False, only actionable ones
            states: List of states to include ("open", "merged", "closed")
            date_qualifier: Optional GitHub search date qualifier
                (e.g. "updated:>=2026-08-01")

        Returns:
            ReviewListResult with processed ReviewInfo objects
        """
        if reviewer is None:
            reviewer = self.get_current_user()

        # Normalize exclude_authors to lowercase for case-insensitive matching
        exclude_authors_lower = {a.lower() for a in exclude_authors} if exclude_authors else set()

        # Determine which states to fetch
        states_set = {s.lower() for s in (states or ["open"])}
        include_open = "open" in states_set
        include_merged = "merged" in states_set
        include_closed = "closed" in states_set

        all_prs: dict[str, dict] = {}
        self._cut_off = False

        # Fetch open PRs (both requested and reviewed)
        if include_open:
            requested_prs = self._fetch_requested_reviews(
                reviewer, repos, author, limit, date_qualifier
            )
            reviewed_prs = self._fetch_reviewed_prs(
                reviewer, repos, author, limit, state="open", date_qualifier=date_qualifier
            )
            for pr_data in requested_prs + reviewed_prs:
                repo = pr_data["repository"]["nameWithOwner"]
                number = pr_data["number"]
                key = f"{repo}#{number}"
                if key not in all_prs:
                    all_prs[key] = pr_data

        # Fetch merged PRs
        if include_merged:
            merged_prs = self._fetch_reviewed_prs(
                reviewer, repos, author, limit, state="merged", date_qualifier=date_qualifier
            )
            for pr_data in merged_prs:
                repo = pr_data["repository"]["nameWithOwner"]
                number = pr_data["number"]
                key = f"{repo}#{number}"
                if key not in all_prs:
                    all_prs[key] = pr_data

        # Fetch closed (unmerged) PRs
        if include_closed:
            closed_prs = self._fetch_reviewed_prs(
                reviewer, repos, author, limit, state="closed", date_qualifier=date_qualifier
            )
            for pr_data in closed_prs:
                repo = pr_data["repository"]["nameWithOwner"]
                number = pr_data["number"]
                key = f"{repo}#{number}"
                if key not in all_prs:
                    all_prs[key] = pr_data

        # Process each PR to compute review status
        reviews: list[ReviewInfo] = []
        for pr_data in all_prs.values():
            review_info = self._process_pr_for_reviewer(pr_data, reviewer, exclude_authors_lower)
            if review_info:
                reviews.append(review_info)

        # Sort by most recently active first, then by status priority
        reviews.sort(key=lambda r: (-r.last_activity.timestamp(), r.status_priority))

        # Filter to actionable if needed (only for open PRs)
        if not include_all and include_open and not include_merged and not include_closed:
            reviews = [r for r in reviews if r.needs_action]

        matched = len(reviews)

        # Apply limit after filtering
        reviews = reviews[:limit]

        action_count = sum(1 for r in reviews if r.needs_action)

        return ReviewListResult(
            reviews=reviews,
            total_count=None if self._cut_off else matched,
            has_more=matched > limit or self._cut_off,
            action_count=action_count,
        )

    def _fetch_requested_reviews(
        self,
        reviewer: str,
        repos: list[str] | None,
        author: str | None,
        limit: int,
        date_qualifier: str | None = None,
    ) -> list[dict]:
        """Fetch PRs where reviewer is requested."""
        query_parts = [f"is:pr is:open review-requested:{reviewer}"]

        if repos:
            # Build repo filter - search API requires separate queries per repo
            # but we can OR repos together with parentheses in a single query
            repo_filter = " ".join(f"repo:{repo}" for repo in repos)
            query_parts.append(repo_filter)

        if author:
            query_parts.append(f"author:{author}")

        if date_qualifier:
            query_parts.append(date_qualifier)

        search_query = " ".join(query_parts)
        return self._search_prs(search_query, limit)

    def _fetch_reviewed_prs(
        self,
        reviewer: str,
        repos: list[str] | None,
        author: str | None,
        limit: int,
        state: str = "open",
        date_qualifier: str | None = None,
    ) -> list[dict]:
        """Fetch PRs that reviewer has reviewed.

        Args:
            reviewer: GitHub username
            repos: List of "owner/repo" strings to filter by
            author: Filter by PR author
            limit: Maximum number of PRs to fetch
            state: PR state - "open", "merged", or "closed" (unmerged)
            date_qualifier: Optional GitHub search date qualifier
        """
        query_parts = [f"is:pr reviewed-by:{reviewer}"]

        # Add state filter
        if state == "open":
            query_parts.append("is:open")
        elif state == "merged":
            query_parts.append("is:merged")
        elif state == "closed":
            query_parts.append("is:closed is:unmerged")

        if repos:
            repo_filter = " ".join(f"repo:{repo}" for repo in repos)
            query_parts.append(repo_filter)

        if author:
            query_parts.append(f"author:{author}")

        if date_qualifier:
            query_parts.append(date_qualifier)

        search_query = " ".join(query_parts)
        return self._search_prs(search_query, limit)

    def _search_prs(self, search_query: str, limit: int) -> list[dict]:
        """Execute a search query and return raw PR data."""
        query = f"""
        {PR_FIELDS_FRAGMENT}
        query($query: String!, $limit: Int!, $cursor: String) {{
            search(query: $query, type: ISSUE, first: $limit, after: $cursor) {{
                issueCount
                pageInfo {{
                    hasNextPage
                    endCursor
                }}
                nodes {{
                    ... on PullRequest {{
                        ...PRFields
                    }}
                }}
            }}
        }}
        """

        all_prs: list[dict] = []
        cursor: str | None = None
        page_size = SEARCH_PAGE_SIZE

        while len(all_prs) < limit:
            search_result, page_size = fetch_search_page(
                self._client,
                query,
                {"query": search_query, "cursor": cursor},
                min(page_size, limit - len(all_prs)),
            )

            nodes = search_result["nodes"]
            for index, node in enumerate(nodes):
                if node:  # Skip null nodes
                    complete_pr_connections(self._client, node)
                    all_prs.append(node)
                    if len(all_prs) >= limit:
                        self._cut_off = self._cut_off or index + 1 < len(nodes)
                        break

            page_info = search_result["pageInfo"]
            if not page_info["hasNextPage"] or len(all_prs) >= limit:
                self._cut_off = self._cut_off or page_info["hasNextPage"]
                break
            cursor = page_info["endCursor"]

        return all_prs

    def _process_pr_for_reviewer(
        self,
        pr_data: dict,
        reviewer: str,
        exclude_authors: set[str] | None = None,
    ) -> ReviewInfo | None:
        """Process raw PR data into ReviewInfo from reviewer's perspective.

        Args:
            pr_data: Raw PR data from GraphQL query
            reviewer: GitHub username of the reviewer
            exclude_authors: Set of lowercased author names to exclude

        Returns:
            ReviewInfo object or None if PR should be excluded
        """
        # Extract basic fields
        repo = pr_data["repository"]["nameWithOwner"]
        number = pr_data["number"]
        title = pr_data["title"]
        author = pr_data["author"]["login"] if pr_data["author"] else "ghost"
        created_at = _parse_datetime(pr_data["createdAt"])
        pr_state = pr_data["state"]  # OPEN, MERGED, or CLOSED

        # Skip if reviewer is the author
        if author.lower() == reviewer.lower():
            return None

        # Skip if author is in exclude list
        if exclude_authors and author.lower() in exclude_authors:
            return None

        # Count unresolved review threads
        unresolved_thread_count = _count_unresolved_threads(pr_data)

        # Determine CI status
        ci_status = _determine_ci_status(pr_data)

        # Process timeline into events
        norms = get_repo_norms(repo)
        events = _extract_timeline_events(pr_data, author, reviewer, norms)

        # Build history string from reviewer's perspective
        history_events = _history_events(events, reviewer)
        history = _history_text(history_events, truncated=is_truncated(pr_data, "timelineItems"))

        # Find last activity time
        last_activity = _find_last_activity(events, created_at)

        # For merged/closed PRs, use the PR state as status
        # For open PRs, compute the review status
        if pr_state == "MERGED":
            status = ReviewStatus.MERGED
            # Use closedAt for wait calculation
            wait_start = _parse_datetime(pr_data.get("closedAt") or pr_data["createdAt"])
        elif pr_state == "CLOSED":
            status = ReviewStatus.CLOSED
            wait_start = _parse_datetime(pr_data.get("closedAt") or pr_data["createdAt"])
        else:
            status, wait_start = compute_review_status(events, reviewer)

        # Calculate wait time in seconds
        now = datetime.now(wait_start.tzinfo)
        wait_seconds = (now - wait_start).total_seconds()

        return ReviewInfo(
            repo=repo,
            number=number,
            title=title,
            history=history,
            status=status,
            wait_seconds=wait_seconds,
            ci_status=ci_status,
            unresolved_thread_count=unresolved_thread_count,
            author=author,
            last_activity=last_activity,
            created_at=created_at,
            mergeable=pr_data.get("mergeable"),
            labels=tuple(n["name"] for n in (pr_data.get("labels") or {}).get("nodes", []) if n),
            draft=pr_data.get("isDraft", False),
            head_sha=pr_data.get("headRefOid"),
            review_decision=pr_data.get("reviewDecision"),
            merge_state=pr_data.get("mergeStateStatus"),
            reviewers=build_reviewers(pr_data, reviewer, norms) or (),
            events=history_events,
        )
