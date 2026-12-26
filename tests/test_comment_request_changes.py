"""Tests for the comment-action's --request-changes option (PR reviews)."""

import json
import subprocess
import sys
from unittest import mock

import pytest

from membrowse.utils import github_comment, github_common, github_review
from membrowse.utils.github_comment import ChangeThreshold, post_summary_comment, review_reasons
from membrowse.utils.github_review import REVIEW_MARKER, ReviewReason, build_review_body

HEAD = 'a' * 40


def _summary(modified_regions=None, alerts=None) -> dict:
    """A /summary API response with one target."""
    return {
        'data': {
            'pr_number': 42,
            'dashboard_url': 'https://membrowse.com/p/x',
            'targets': [{
                'target_name': 'stm32',
                'changes_summary': {
                    'changes': {'regions': {'modified': modified_regions or []}},
                },
                'alerts': alerts or {},
            }],
        }
    }


def _region(name, old, new):
    return {'name': name, 'used_size': new, 'limit_size': 1 << 20, 'old': {'used_size': old}}


GREW = _summary([_region('FLASH', 10_000, 12_048)])      # +2,048
SHRANK = _summary([_region('FLASH', 12_048, 10_000)])    # -2,048
SMALL = _summary([_region('FLASH', 10_000, 10_100)])     # +100
WITHIN = _summary()
OVER_BUDGET = _summary(alerts={'budgets': [{
    'budget_name': 'ram', 'exceeded_regions': ['RAM'],
    'current_usage': {'RAM': 5_000}, 'limits': {'RAM': 4_096},
    'exceeded_by': {'RAM': 904},
}]})


class FakeGh:
    """Stands in for the gh CLI: PR comments, the PR head and its reviews."""

    def __init__(self, reviews=None, head=HEAD, fail_reviews=False, prs=None):
        self.reviews = reviews or []
        self.head = head
        self.prs = [{'number': 42, 'headRefOid': head}] if prs is None else prs
        self.fail_reviews = fail_reviews
        self.calls = []

    def __call__(self, cmd, **_kwargs):
        self.calls.append(cmd)
        path = next((arg for arg in cmd if arg.startswith('repos/')), '')
        stdout = ''
        if '/reviews' in path and self.fail_reviews and 'POST' in cmd:
            raise subprocess.CalledProcessError(
                1, cmd, stderr=b'HTTP 403: Resource not accessible by integration')
        if cmd[:3] == ['gh', 'pr', 'list']:
            stdout = json.dumps(self.prs)
        elif path.endswith('/reviews?per_page=100'):
            stdout = ''.join(json.dumps(review) + '\n' for review in self.reviews)
        elif path.endswith('/pulls/42'):
            stdout = self.head + '\n'
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout.encode(), stderr=b'')

    def _review_calls(self, method, suffix=''):
        return [cmd for cmd in self.calls if method in cmd
                and any(arg.startswith('repos/') and arg.endswith(suffix) for arg in cmd)
                and any('/reviews' in arg for arg in cmd)]

    @property
    def requested(self):
        """Bodies of new change requests."""
        return [_field(cmd, 'body') for cmd in self._review_calls('POST')]

    @property
    def edited(self):
        """(review id, body) of edited reviews."""
        return [(int(_path(cmd).rsplit('/', 1)[1]), _field(cmd, 'body'))
                for cmd in self._review_calls('PUT')
                if not _path(cmd).endswith('/dismissals')]

    @property
    def dismissed(self):
        """Ids of dismissed reviews."""
        return [int(_path(cmd).split('/')[-2]) for cmd in self._review_calls('PUT', '/dismissals')]


def _path(cmd):
    return next(arg for arg in cmd if arg.startswith('repos/'))


def _field(cmd, name):
    return next(cmd[i + 1].split('=', 1)[1] for i, arg in enumerate(cmd)
                if arg == '-f' and cmd[i + 1].startswith(f'{name}='))


# The usage each key has in GREW / OVER_BUDGET, as a review of them records it.
USED = {'stm32/FLASH/min_change': 12_048, 'stm32/RAM/ram': 5_000}


def _review(review_id, state, keys, used=None):
    used = {**USED, **(used or {})}
    body = build_review_body([ReviewReason(key, key, used[key]) for key in keys])
    return {'id': review_id, 'state': state, 'body': body}


def _post(tmp_path, response, gh, **kwargs):
    path = tmp_path / 'summary.json'
    path.write_text(json.dumps(response), encoding='utf-8')
    kwargs.setdefault('request_changes', True)
    with mock.patch.object(github_comment, 'is_gh_cli_available', return_value=True), \
            mock.patch.object(github_common.subprocess, 'run', gh), \
            mock.patch.object(github_review.subprocess, 'run', gh):
        post_summary_comment(str(path), **kwargs)


def _context(response):
    return github_comment.build_summary_template_context(response)


def test_reasons_alerts_without_threshold():
    """Without min_change only budget alerts count."""
    assert not review_reasons(_context(GREW))
    reasons = review_reasons(_context(OVER_BUDGET))
    assert [reason.key for reason in reasons] == ['stm32/RAM/ram']
    assert '904 bytes' in reasons[0].text and '*ram*' in reasons[0].text


@pytest.mark.parametrize('response, threshold, keys', [
    (GREW, ChangeThreshold(2048), ['stm32/FLASH/min_change']),
    (GREW, ChangeThreshold(2049), []),
    (GREW, ChangeThreshold(20, percent=True), ['stm32/FLASH/min_change']),
    (SHRANK, ChangeThreshold(1), []),  # shrinking never asks for changes
    (SMALL, ChangeThreshold(512), []),
])
def test_reasons_growth(response, threshold, keys):
    """With a threshold, regions that grew by at least it count."""
    assert [reason.key for reason in review_reasons(_context(response), threshold)] == keys


def test_requests_changes(tmp_path):
    """Over the threshold: the comment is posted and a change request submitted."""
    gh = FakeGh()
    _post(tmp_path, GREW, gh, min_change='1KB', commit_sha=HEAD[:7])
    assert any(cmd[:3] == ['gh', 'pr', 'comment'] for cmd in gh.calls)
    [body] = gh.requested
    assert REVIEW_MARKER in body and 'stm32** FLASH grew by +2,048 bytes' in body
    assert 'https://membrowse.com/p/x' in body
    post = gh._review_calls('POST')[0]  # pylint: disable=protected-access
    assert _field(post, 'event') == 'REQUEST_CHANGES'
    assert _field(post, 'commit_id') == HEAD  # the full SHA, not the prefix


def test_off_by_default(tmp_path):
    """Without request_changes no review is touched."""
    gh = FakeGh()
    _post(tmp_path, OVER_BUDGET, gh, request_changes=False)
    assert not any('/reviews' in arg for cmd in gh.calls for arg in cmd)


def test_nothing_to_do(tmp_path):
    """Within limits and no earlier request: no review calls beyond the lookup."""
    gh = FakeGh()
    _post(tmp_path, SMALL, gh, min_change='1KB')
    assert not gh.requested and not gh.edited and not gh.dismissed


def test_updates_active_request(tmp_path):
    """Still over a limit on a later push: the same review is edited."""
    gh = FakeGh([_review(5, 'CHANGES_REQUESTED', ['stm32/FLASH/min_change'])])
    _post(tmp_path, OVER_BUDGET, gh)
    assert not gh.requested
    assert [review_id for review_id, _ in gh.edited] == [5]
    assert 'stm32/RAM/ram' in gh.edited[0][1]


def test_dismisses_when_fixed(tmp_path):
    """Back within limits: the action clears the keys and dismisses its review."""
    gh = FakeGh([_review(5, 'CHANGES_REQUESTED', ['stm32/FLASH/min_change'])])
    _post(tmp_path, SHRANK, gh, min_change='1KB')
    assert gh.dismissed == [5]
    [(review_id, body)] = gh.edited
    assert review_id == 5 and '**Resolved:**' in body
    assert github_review._review_keys(body) == {}  # pylint: disable=protected-access


def test_maintainer_dismissal_is_respected(tmp_path):
    """A maintainer dismissed the request for these regions: do not ask again."""
    gh = FakeGh([_review(5, 'DISMISSED', ['stm32/FLASH/min_change'])])
    _post(tmp_path, GREW, gh, min_change='1KB')
    assert not gh.requested


def test_accepted_region_grown_further_asks_again(tmp_path):
    """FLASH was accepted at a smaller usage and has grown past it since."""
    gh = FakeGh([_review(5, 'DISMISSED', ['stm32/FLASH/min_change'],
                         used={'stm32/FLASH/min_change': 11_000})])
    _post(tmp_path, GREW, gh, min_change='1KB')
    [body] = gh.requested
    # pylint: disable=protected-access
    assert github_review._review_keys(body) == {'stm32/FLASH/min_change': 12_048}


def test_accepted_region_at_or_below_accepted_usage(tmp_path):
    """FLASH accepted at a larger usage than it has now: not flagged."""
    gh = FakeGh([_review(5, 'DISMISSED', ['stm32/FLASH/min_change'],
                         used={'stm32/FLASH/min_change': 20_000})])
    _post(tmp_path, GREW, gh, min_change='1KB')
    assert not gh.requested


def test_new_region_asks_again(tmp_path):
    """A region the dismissed review did not name gets a new request."""
    gh = FakeGh([_review(5, 'DISMISSED', ['stm32/FLASH/min_change'])])
    _post(tmp_path, OVER_BUDGET, gh)
    assert len(gh.requested) == 1


def test_new_request_leaves_out_accepted_regions(tmp_path):
    """A new request names only the regions nobody accepted yet."""
    both = _summary([_region('FLASH', 10_000, 12_048)],
                    alerts=OVER_BUDGET['data']['targets'][0]['alerts'])
    gh = FakeGh([_review(5, 'DISMISSED', ['stm32/FLASH/min_change'])])
    _post(tmp_path, both, gh, min_change='1KB')
    [body] = gh.requested
    # pylint: disable=protected-access
    assert github_review._review_keys(body) == {'stm32/RAM/ram': 5_000}
    assert 'FLASH' not in body.split('-->', 2)[2]


def test_accepted_region_does_not_keep_review_open(tmp_path):
    """FLASH accepted, RAM flagged then fixed while FLASH is still over: the
    active review is dismissed rather than kept open for FLASH alone."""
    gh = FakeGh([_review(5, 'DISMISSED', ['stm32/FLASH/min_change']),
                 _review(6, 'CHANGES_REQUESTED', ['stm32/RAM/ram'])])
    _post(tmp_path, GREW, gh, min_change='1KB')
    assert gh.dismissed == [6] and not gh.requested
    [(review_id, body)] = gh.edited
    assert review_id == 6 and 'already accepted' in body


def test_resolved_then_regressed_asks_again(tmp_path):
    """The action's own dismissal (keys cleared) does not count as accepted."""
    resolved = _review(5, 'DISMISSED', ['stm32/FLASH/min_change'])
    resolved['body'] = github_review._resolved_body(resolved['body'])  # pylint: disable=protected-access
    gh = FakeGh([resolved])
    _post(tmp_path, GREW, gh, min_change='1KB')
    assert len(gh.requested) == 1


def test_ignores_other_reviews(tmp_path):
    """Reviews without the marker are not the action's."""
    gh = FakeGh([{'id': 5, 'state': 'CHANGES_REQUESTED', 'body': 'Please shrink FLASH'}])
    _post(tmp_path, SHRANK, gh, min_change='1KB')
    assert not gh.dismissed and not gh.edited


def test_finds_reviews_posted_with_a_personal_token(tmp_path):
    """The author type is not checked: a review a PAT posted is still found."""
    review = {**_review(5, 'CHANGES_REQUESTED', ['stm32/FLASH/min_change']), 'type': 'User'}
    gh = FakeGh([review])
    _post(tmp_path, SHRANK, gh, min_change='1KB')
    assert gh.dismissed == [5]


def test_one_active_review_is_kept(tmp_path):
    """Several active reviews: the newest is updated, the older dismissed."""
    gh = FakeGh([_review(5, 'CHANGES_REQUESTED', ['stm32/FLASH/min_change']),
                 _review(6, 'CHANGES_REQUESTED', ['stm32/FLASH/min_change'])])
    _post(tmp_path, GREW, gh, min_change='1KB')
    assert gh.dismissed == [5] and not gh.requested
    assert [review_id for review_id, _ in gh.edited] == [5, 6]
    assert 'Superseded' in gh.edited[0][1]


def test_stale_commit_is_skipped(tmp_path):
    """A run for an older commit leaves the newer head's review alone."""
    gh = FakeGh([_review(5, 'CHANGES_REQUESTED', ['stm32/FLASH/min_change'])], head='b' * 40)
    _post(tmp_path, SHRANK, gh, min_change='1KB', commit_sha=HEAD)
    assert not gh.dismissed and not gh.requested
    assert not any(arg.endswith('/reviews?per_page=100') for cmd in gh.calls for arg in cmd)


def test_permission_error_is_a_warning(tmp_path, caplog):
    """A read-only token logs a hint instead of failing the step."""
    gh = FakeGh(fail_reviews=True)
    _post(tmp_path, OVER_BUDGET, gh)
    assert 'pull-requests: write' in caplog.text
    assert any(cmd[:3] == ['gh', 'pr', 'comment'] for cmd in gh.calls)


def test_keys_cannot_end_the_html_comment():
    """A '-->' in a target name stays inside the keys marker."""
    body = build_review_body([ReviewReason('evil-->/FLASH', 'x')])
    # pylint: disable=protected-access
    assert github_review._review_keys(body) == {'evil-->/FLASH': 0}


def test_cli_flags(tmp_path):
    """--request-changes and --commit-sha reach post_summary_comment."""
    path = tmp_path / 'summary.json'
    path.write_text(json.dumps(GREW), encoding='utf-8')
    argv = ['github_comment', '--summary-json', str(path),
            '--request-changes', '--commit-sha', HEAD]
    with mock.patch.object(sys, 'argv', argv), \
            mock.patch.object(github_comment, 'post_summary_comment') as post:
        github_comment.main()
    assert post.call_args.kwargs['request_changes'] is True
    assert post.call_args.kwargs['commit_sha'] == HEAD


def test_cli_file_mode_passes_commit_sha(tmp_path):
    """In file mode --commit-sha reaches post_combined_pr_comment too."""
    path = tmp_path / 'results.json'
    path.write_text(json.dumps({'pr_number': 42}), encoding='utf-8')
    argv = ['github_comment', str(path), '--request-changes', '--commit-sha', HEAD]
    with mock.patch.object(sys, 'argv', argv), \
            mock.patch.object(github_comment, 'post_combined_pr_comment') as post:
        github_comment.main()
    assert post.call_args.kwargs['request_changes'] is True
    assert post.call_args.kwargs['commit_sha'] == HEAD


LIMITS = _summary([_region('FLASH', 10_000, 12_048)], alerts={'budgets': [
    {'budget_name': 'Absolute limit', 'exceeded_regions': ['FLASH'],
     'current_usage': {'FLASH': 12_048}, 'limits': {'FLASH': 12_000},
     'exceeded_by': {'FLASH': 48}},
    {'budget_name': 'Increase threshold', 'exceeded_regions': ['FLASH'],
     'current_usage': {'FLASH': 2_048}, 'limits': {'FLASH': 1_024},
     'exceeded_by': {'FLASH': 1_024}},
]})


def test_limits_on_one_region_are_kept_apart():
    """An absolute limit (usage) and an increase threshold (growth) on the
    same region are separate reasons, each with its own kind of value."""
    reasons = review_reasons(_context(LIMITS))
    assert {r.key: r.used for r in reasons} == {
        'stm32/FLASH/Absolute limit': 12_048,
        'stm32/FLASH/Increase threshold': 2_048,
    }
    texts = {r.key: r.text for r in reasons}
    assert 'FLASH grew by 2,048 bytes, over the *Increase threshold* (1,024 bytes)' \
        in texts['stm32/FLASH/Increase threshold']
    assert 'FLASH: 12,048 bytes exceeds *Absolute limit* (12,000 bytes)' \
        in texts['stm32/FLASH/Absolute limit']


def test_accepted_limits_on_one_region_stay_accepted(tmp_path):
    """Both limits on FLASH were accepted at these values: a later run with
    the same values does not ask again (the growth no longer masks the usage)."""
    keys = ['stm32/FLASH/Absolute limit', 'stm32/FLASH/Increase threshold']
    used = {'stm32/FLASH/Absolute limit': 12_048, 'stm32/FLASH/Increase threshold': 2_048}
    gh = FakeGh([_review(5, 'DISMISSED', keys, used=used)])
    _post(tmp_path, LIMITS, gh)
    assert not gh.requested and not gh.edited


def test_absolute_limit_regrown_asks_again(tmp_path):
    """Accepted at a smaller usage, the absolute limit is flagged again alone."""
    keys = ['stm32/FLASH/Absolute limit', 'stm32/FLASH/Increase threshold']
    used = {'stm32/FLASH/Absolute limit': 12_010, 'stm32/FLASH/Increase threshold': 2_048}
    gh = FakeGh([_review(5, 'DISMISSED', keys, used=used)])
    _post(tmp_path, LIMITS, gh)
    [body] = gh.requested
    # pylint: disable=protected-access
    assert github_review._review_keys(body) == {'stm32/FLASH/Absolute limit': 12_048}


def _resolve_no_report(gh, **kwargs):
    kwargs.setdefault('request_changes', True)
    with mock.patch.object(github_comment, 'is_gh_cli_available', return_value=True), \
            mock.patch.object(github_comment.subprocess, 'run', gh), \
            mock.patch.object(github_review.subprocess, 'run', gh):
        github_comment.resolve_review_without_report(HEAD, **kwargs)


def test_no_report_dismisses_open_review():
    """A commit whose build was skipped crosses no limit: the open MemBrowse
    review is dismissed, found through the PR whose head is the commit."""
    gh = FakeGh([_review(5, 'CHANGES_REQUESTED', ['stm32/FLASH/min_change'])])
    _resolve_no_report(gh)
    assert gh.dismissed == [5] and not gh.requested
    [(_, body)] = gh.edited
    assert github_review.NO_REPORT_MESSAGE in body
    assert github_review._review_keys(body) == {}  # pylint: disable=protected-access
    assert not any(cmd[:3] == ['gh', 'pr', 'comment'] for cmd in gh.calls)


def test_no_report_keeps_accepted_dismissals():
    """A maintainer's dismissal is left as it is (it keeps its keys)."""
    gh = FakeGh([_review(5, 'DISMISSED', ['stm32/FLASH/min_change'])])
    _resolve_no_report(gh)
    assert not gh.dismissed and not gh.edited and not gh.requested


def test_no_report_without_request_changes_does_nothing():
    """Without request_changes a missing report touches nothing."""
    gh = FakeGh([_review(5, 'CHANGES_REQUESTED', ['stm32/FLASH/min_change'])])
    _resolve_no_report(gh, request_changes=False)
    assert not gh.calls


def test_no_report_without_open_pr():
    """No open PR has the commit as its head: nothing is updated."""
    gh = FakeGh([_review(5, 'CHANGES_REQUESTED', ['stm32/FLASH/min_change'])],
                prs=[{'number': 7, 'headRefOid': 'b' * 40}])
    _resolve_no_report(gh)
    assert not gh.dismissed and not gh.edited


def test_no_report_stale_commit():
    """The PR has moved on from the commit: its review is left alone."""
    gh = FakeGh([_review(5, 'CHANGES_REQUESTED', ['stm32/FLASH/min_change'])], head='b' * 40)
    _resolve_no_report(gh, pr_number='42')
    assert not gh.dismissed and not gh.edited


def test_cli_no_report():
    """--no-report needs --commit-sha and reaches resolve_review_without_report."""
    argv = ['github_comment', '--no-report', '--commit-sha', HEAD, '--request-changes',
            '--pr-number', '42']
    with mock.patch.object(sys, 'argv', argv), \
            mock.patch.object(github_comment, 'resolve_review_without_report') as resolve:
        github_comment.main()
    resolve.assert_called_once_with(HEAD, '42', True)
    with mock.patch.object(sys, 'argv', ['github_comment', '--no-report']), \
            pytest.raises(SystemExit):
        github_comment.main()


def test_queued_upload_keeps_the_open_review():
    """In file mode, the answer to an upload queued behind its base has no
    changes or alerts; that does not mean the commit crosses no limit."""
    queued = {'target_name': 'stm32', 'pr_number': 42,
              'api_response': {'success': True, 'data': {'status': 'deferred'}}}
    gh = FakeGh([_review(5, 'CHANGES_REQUESTED', ['stm32/RAM/ram'])])
    with mock.patch.object(github_comment, 'is_gh_cli_available', return_value=True), \
            mock.patch.object(github_common.subprocess, 'run', gh), \
            mock.patch.object(github_review.subprocess, 'run', gh):
        github_comment.post_combined_pr_comment([queued], request_changes=True, commit_sha=HEAD)
    assert not gh.dismissed and not gh.edited
