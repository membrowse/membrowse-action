"""Request changes on a pull request when memory crosses a limit.

The comment-action's ``request_changes`` option submits a PR review with the
"Request changes" verdict instead of failing CI: the PR stays mergeable (as
far as the repository's branch protection allows), and a maintainer who
accepts the increase dismisses the review, which leaves the decision and its
reason in the PR's timeline.

One MemBrowse review is kept per PR, found by a marker in its body:

- still over a limit and a review is active: its text is updated;
- over a limit and no review is active: a new one is submitted;
- back within the limits: the active review is dismissed by the action.

A region named in a review a maintainer dismissed is accepted, for the limit
it crossed, at the usage it had then (its growth, for an increase threshold):
it is left out of later reviews until it grows past that usage, and
a review left with nothing else to ask about is dismissed by the action too.

The review body records which target/region/limit keys it named, with their usage,
so the action can tell a maintainer's dismissal (keys kept) from its own (keys
cleared before dismissing).

Reviews are found by the marker alone, not by author type, so the action also
works with a personal access token in ``GH_TOKEN``.
"""

import json
import logging
import re
import subprocess
from typing import NamedTuple, Optional

from .github_common import GH_COMMENT_TIMEOUT, GH_LIST_COMMENTS_TIMEOUT, get_pr_number

logger = logging.getLogger(__name__)

REVIEW_MARKER = "<!-- membrowse-pr-review -->"
_KEYS_RE = re.compile(r'<!-- membrowse-review-keys: (.*?) -->')
_SHA_RE = re.compile(r'[0-9a-fA-F]{7,40}')

RESOLVED_MESSAGE = "Memory is back within the configured limits."
ACCEPTED_MESSAGE = ("The remaining memory increases were already accepted by a maintainer; "
                    "nothing left to review.")
SUPERSEDED_MESSAGE = "Superseded by a newer MemBrowse review."
NO_REPORT_MESSAGE = ("No memory report for this commit (its build was skipped); "
                     "nothing crosses a limit.")


_PERMISSION_HINT = (
    "Requesting changes needs 'permissions: pull-requests: write' on the job. "
    "Pull requests from forks get a read-only token in 'pull_request' "
    "workflows; post the comment from a 'workflow_run' workflow instead."
)


class ReviewReason(NamedTuple):
    """One reason to request changes: ``key`` names the target, region and
    limit (to recognise a dismissed review), ``text`` is the line shown to
    people, ``used`` is what the limit measures in bytes, the region's usage
    or, for an increase threshold, its growth (an accepted key is flagged
    again only once it goes past the value it was accepted at)."""
    key: str
    text: str
    used: int = 0


class _Review(NamedTuple):
    review_id: int
    state: str
    body: str


def _gh(args: list[str], timeout: int = GH_COMMENT_TIMEOUT) -> str:
    result = subprocess.run(
        ['gh', 'api', *args], check=True, capture_output=True, timeout=timeout,
    )
    return result.stdout.decode('utf-8')


def _review_keys(body: str) -> dict[str, int]:
    """The target/region keys a review named, with the usage it saw."""
    match = _KEYS_RE.search(body or '')
    if not match:
        return {}
    try:
        keys = json.loads(match.group(1))
    except json.JSONDecodeError:
        return {}
    if not isinstance(keys, dict):
        return {}
    return {str(key): used for key, used in keys.items() if isinstance(used, int)}


def _keys_marker(usage: dict[str, int]) -> str:
    # '>' is escaped so a target or region name cannot end the HTML comment.
    encoded = json.dumps(dict(sorted(usage.items()))).replace('>', '\\u003e')
    return f"<!-- membrowse-review-keys: {encoded} -->"


def _list_reviews(pr_number: str) -> list[_Review]:
    """The MemBrowse reviews on a PR, found by the marker in their body."""
    output = _gh(
        ['--paginate', f'repos/{{owner}}/{{repo}}/pulls/{pr_number}/reviews?per_page=100',
         '--jq', '.[] | {id, state, body}'],
        timeout=GH_LIST_COMMENTS_TIMEOUT,
    )
    reviews = []
    for line in output.splitlines():
        try:
            review = json.loads(line)
        except json.JSONDecodeError:
            continue
        if REVIEW_MARKER in (review.get('body') or ''):
            reviews.append(_Review(review['id'], review.get('state', ''), review['body']))
    return reviews


def find_pr_for_commit(commit_sha: str) -> Optional[str]:
    """The number of the open PR whose head is ``commit_sha``, or None.

    Searches by SHA, which also finds PRs from forks (a workflow_run event
    does not list those in ``pull_requests``)."""
    output = subprocess.run(
        ['gh', 'pr', 'list', '--state', 'open', '--search', commit_sha,
         '--json', 'number,headRefOid'],
        check=True, capture_output=True, timeout=GH_LIST_COMMENTS_TIMEOUT,
    ).stdout.decode('utf-8')
    for pr in json.loads(output or '[]'):
        if str(pr.get('headRefOid', '')).lower().startswith(commit_sha.lower()):
            return str(pr['number'])
    return None


def _pr_head_sha(pr_number: str) -> str:
    return _gh([f'repos/{{owner}}/{{repo}}/pulls/{pr_number}', '--jq', '.head.sha']).strip()


def build_review_body(reasons: list[ReviewReason], dashboard_url: Optional[str] = None) -> str:
    """The text of a MemBrowse change request."""
    lines = [
        REVIEW_MARKER,
        _keys_marker({reason.key: reason.used for reason in reasons}),
        "**MemBrowse:** this pull request takes memory past the limits set for this "
        "repository:",
        "",
        *(f"- {reason.text}" for reason in reasons),
        "",
    ]
    details = "See the MemBrowse memory report comment"
    if dashboard_url:
        details += f" or [explore what changed]({dashboard_url})"
    lines.append(
        f"{details}. If the increase is intended, a maintainer can dismiss this review; "
        "MemBrowse will not ask again unless these regions grow further."
    )
    return '\n'.join(lines) + '\n'


def _resolved_body(body: str, message: str = RESOLVED_MESSAGE) -> str:
    """A review body with its keys cleared, so that the action's own dismissal
    is not mistaken for a maintainer accepting the increase."""
    return _KEYS_RE.sub(lambda _: _keys_marker({}), body) + f"\n**Resolved:** {message}\n"


def _not_accepted(reasons: list[ReviewReason], reviews: list[_Review]) -> list[ReviewReason]:
    """The reasons a maintainer has not accepted yet. A region named in a
    request a maintainer dismissed is left out until it grows past the usage
    it was accepted at, so one accepted increase never keeps a review open."""
    accepted: dict[str, int] = {}
    for review in reviews:
        if review.state == 'DISMISSED':
            for key, used in _review_keys(review.body).items():
                accepted[key] = max(accepted.get(key, used), used)
    pending = [reason for reason in reasons
               if reason.key not in accepted or reason.used > accepted[reason.key]]
    if len(pending) < len(reasons):
        logger.info("A maintainer already accepted %s; not flagging again",
                    ', '.join(sorted({r.key for r in reasons} - {r.key for r in pending})))
    return pending


def sync_review(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    pr_number: str,
    reasons: list[ReviewReason],
    commit_sha: Optional[str] = None,
    dashboard_url: Optional[str] = None,
    resolved_message: str = RESOLVED_MESSAGE,
    may_dismiss: bool = True,
) -> None:
    """
    Request changes on a PR while ``reasons`` is non-empty, and dismiss the
    request once it is empty. See the module docstring for the rules.

    Args:
        pr_number: The PR number
        reasons: Why the PR crosses a limit; empty when it does not
        commit_sha: The commit the reasons were computed for. When given and
            the PR has moved on to a newer head, nothing is done, so that a
            late run cannot undo the verdict on a newer commit.
        dashboard_url: Link to the change on MemBrowse, for the review text
        resolved_message: Why an open review is dismissed when ``reasons``
            is empty
        may_dismiss: False when some of the commit's reports are pending, so
            that no reasons does not mean within the limits: an open review
            is then left as it is

    Raises:
        subprocess.CalledProcessError: If a gh command fails
        ValueError: If the PR number is invalid
    """
    pr_num = get_pr_number(pr_number)

    if commit_sha and not _SHA_RE.fullmatch(commit_sha):
        commit_sha = None  # a branch name or similar: nothing to compare
    if commit_sha:
        head = _pr_head_sha(pr_num)
        if head and not head.lower().startswith(commit_sha.lower()):
            logger.info("PR #%s has moved on from %s to %s; leaving its review alone",
                        pr_num, commit_sha[:12], head[:12])
            return
        commit_sha = head or None  # the full SHA, for the review's commit_id

    reviews = _list_reviews(pr_num)
    active = [review for review in reviews if review.state == 'CHANGES_REQUESTED']
    base = f'repos/{{owner}}/{{repo}}/pulls/{pr_num}/reviews'

    pending = _not_accepted(reasons, reviews)

    if not pending:
        if not may_dismiss:
            logger.info("Some reports are pending; leaving any MemBrowse review open")
            return
        message = resolved_message if not reasons else ACCEPTED_MESSAGE
        for review in active:
            logger.info("Nothing left to review; dismissing MemBrowse review %d",
                        review.review_id)
            _dismiss(base, review, message)
        return

    body = build_review_body(pending, dashboard_url)
    if active:
        # Keep one open review: update the newest, dismiss any older ones.
        *older, newest = active
        for review in older:
            logger.info("Dismissing older MemBrowse review %d", review.review_id)
            _dismiss(base, review, SUPERSEDED_MESSAGE)
        logger.info("Updating MemBrowse change request %d", newest.review_id)
        _gh(['--method', 'PUT', f'{base}/{newest.review_id}', '-f', f'body={body}'])
        return

    logger.info("Requesting changes on PR #%s: %s", pr_num,
                ', '.join(sorted(reason.key for reason in pending)))
    args = ['--method', 'POST', base, '-f', 'event=REQUEST_CHANGES', '-f', f'body={body}']
    if commit_sha:
        args += ['-f', f'commit_id={commit_sha}']
    _gh(args)


def _dismiss(base: str, review: _Review, message: str) -> None:
    """Clear a review's keys, then dismiss it as the action."""
    _gh(['--method', 'PUT', f'{base}/{review.review_id}',
         '-f', f'body={_resolved_body(review.body, message)}'])
    _gh(['--method', 'PUT', f'{base}/{review.review_id}/dismissals',
         '-f', f'message={message}', '-f', 'event=DISMISS'])


def handle_review_error(error: Exception) -> None:
    """Log a failed review call as a warning; the comment is unaffected."""
    message = f"Failed to update the MemBrowse PR review: {error}"
    stderr = getattr(error, 'stderr', None)
    if stderr:
        stderr = stderr.decode('utf-8') if isinstance(stderr, bytes) else stderr
        message += f"\ngh stderr: {stderr.strip()}"
        if 'not accessible' in stderr or '403' in stderr:
            message += f"\n{_PERMISSION_HINT}"
    logger.warning(message)
