"""The comparison base of a pull_request report: the test merge commit's
first parent when the job built it (issue #235), or the head of the PR it is
stacked on when that first parent is another PR's test merge."""

import json
import os
import subprocess
import tempfile
from unittest.mock import MagicMock, patch

import requests

from membrowse.utils.git import _pr_merge_commit_base, detect_github_metadata


class _PullRequestJob:  # pylint: disable=too-few-public-methods
    """Runs detect_github_metadata for a pull_request job on fake git."""

    @staticmethod
    def _sha(n):
        """Sha."""
        return f'{n:040x}'

    def _run(self, head_checked_out, merge_parents, objects=None, env=None):
        """detect_github_metadata for a PR whose base moved from B1 to B2.

        objects maps other local commits to (parents, subject)."""
        head, b1, b2, merge = self._sha(2), self._sha(11), self._sha(12), self._sha(99)
        objects = {merge: (merge_parents, 'parent in the message'), **(objects or {})}
        event = {'pull_request': {
            'number': 7, 'title': 'x',
            'head': {'sha': head, 'ref': 'feature'},
            'base': {'sha': b1, 'ref': 'main'}}}

        def side_effect(cmd, **_):
            if cmd == ['rev-parse', 'HEAD']:
                return head_checked_out
            if cmd[:2] == ['cat-file', 'commit']:
                if cmd[-1] not in objects:
                    return None
                parents, subject = objects[cmd[-1]]
                return '\n'.join([f'tree {self._sha(5)}',
                                  *(f'parent {p}' for p in parents),
                                  'author a <a> 0 +0000', '', subject, '', 'body'])
            if cmd[0] == 'rev-list':
                return head if cmd[-1] == head else None
            if 'symbolic-ref' in cmd or 'for-each-ref' in cmd:
                return 'feature'
            return None

        with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
            json.dump(event, f)
            event_path = f.name
        try:
            with patch.dict(os.environ, {
                    'GITHUB_EVENT_NAME': 'pull_request', 'GITHUB_EVENT_PATH': event_path,
                    'GITHUB_SHA': merge, 'GITHUB_REPOSITORY': '', 'GITHUB_TOKEN': '',
                    'GITHUB_RUN_ATTEMPT': '1', **(env or {})}), \
                    patch('membrowse.utils.git.run_git_command', side_effect=side_effect):
                return detect_github_metadata(), head, b1, b2, merge
        finally:
            os.unlink(event_path)


class TestPullRequestMergeCommitBase(_PullRequestJob):
    """A pull_request job that built GitHub's test merge commit compares
    against the merge commit's first parent (issue #235)."""

    def test_merge_commit_build_bases_on_its_first_parent(self):
        """pr.base.sha still says B1, but the binary contains B2."""
        head, b2, merge = self._sha(2), self._sha(12), self._sha(99)
        metadata, *_ = self._run(merge, [b2, head])
        assert metadata['commit_hash'] == head
        assert metadata['base_commit_hash'] == b2

    def test_head_build_keeps_the_event_base(self):
        """A job that checked out the PR head built no merge commit."""
        head, b1 = self._sha(2), self._sha(11)
        metadata, *_ = self._run(head, [self._sha(12), head])
        assert metadata['base_commit_hash'] == b1

    def test_no_repository_keeps_the_event_base(self):
        """git HEAD unknown (e.g. the checkout is in a subdirectory)."""
        metadata, _, b1, *_ = self._run(None, [])
        assert metadata['base_commit_hash'] == b1

    def test_unexpected_parents_keep_the_event_base(self):
        """Not the PR's merge commit: a second parent other than the PR head,
        or not a merge at all."""
        merge, b2 = self._sha(99), self._sha(12)
        for parents in ([b2, self._sha(3)], [b2]):
            metadata, _, b1, *_ = self._run(merge, parents)
            assert metadata['base_commit_hash'] == b1


class TestStackedPullRequestBase(_PullRequestJob):
    """A PR stacked on another open PR is built on that PR's test merge
    commit, which never gets a report; the base is that PR's head, under
    which its build of the test merge is filed."""

    def _stack(self):
        """PR B (head) on PR A: A's head a2, A's test merge ta = a2 into m."""
        return self._sha(2), self._sha(21), self._sha(31), self._sha(41)

    def test_local_test_merge_bases_on_its_head(self):
        """ta = 'Merge a2 into m' is local: compare against a2."""
        head, a2, m, ta = self._stack()
        metadata, *_ = self._run(self._sha(99), [ta, head], objects={
            ta: ([m, a2], f'Merge {a2} into {m}')})
        assert metadata['base_commit_hash'] == a2

    def test_base_pr_moved_on(self):
        """pr.base.sha still names A's old head a1; the test merge holds a2,
        whose report is the one built from the same test merge."""
        head, a2, m, ta = self._stack()
        metadata, _, a1, *_ = self._run(self._sha(99), [ta, head], objects={
            ta: ([m, a2], f'Merge {a2} into {m}')})
        assert a1 != a2
        assert metadata['base_commit_hash'] == a2

    def test_shallow_test_merge_read_through_the_api(self):
        """At fetch-depth 1 ta is not local: its parents and subject come
        from the git database API."""
        head, a2, m, ta = self._stack()
        resp = MagicMock(status_code=200)
        resp.json.return_value = {'sha': ta, 'message': f'Merge {a2} into {m}\n',
                                  'parents': [{'sha': m}, {'sha': a2}]}
        with patch('membrowse.utils.git.requests.get', return_value=resp) as get:
            metadata, *_ = self._run(self._sha(99), [ta, head], env={
                'GITHUB_REPOSITORY': 'o/r', 'GITHUB_TOKEN': 't'})
        assert metadata['base_commit_hash'] == a2
        assert get.call_args.args[0] == f'https://api.github.com/repos/o/r/git/commits/{ta}'

    def test_api_failure_keeps_the_first_parent(self):
        """Unreadable first parent: the #238 behaviour, right for every PR
        into a real branch."""
        head, _, _, ta = self._stack()
        with patch('membrowse.utils.git.requests.get',
                   side_effect=requests.ConnectionError('down')):
            metadata, *_ = self._run(self._sha(99), [ta, head], env={
                'GITHUB_REPOSITORY': 'o/r', 'GITHUB_TOKEN': 't'})
        assert metadata['base_commit_hash'] == ta

    def test_branch_merge_commit_is_not_a_test_merge(self):
        """A merge made on the base branch keeps being the base."""
        head, a2, m, tip = self._stack()
        for subject in ("Merge branch 'main' into feature-a",
                        'Merge pull request #12 from o/feature',
                        f'Merge {m} into {a2}'):  # SHAs not its own parents in order
            metadata, *_ = self._run(self._sha(99), [tip, head], objects={
                tip: ([m, a2], subject)})
            assert metadata['base_commit_hash'] == tip

    def test_first_parent_equal_to_event_base_needs_no_lookup(self):
        """The base branch did not move: no API call."""
        head, b1 = self._sha(2), self._sha(11)
        with patch('membrowse.utils.git.requests.get') as get:
            metadata, *_ = self._run(self._sha(99), [b1, head], env={
                'GITHUB_REPOSITORY': 'o/r', 'GITHUB_TOKEN': 't'})
        assert metadata['base_commit_hash'] == b1
        get.assert_not_called()


def _git(cwd, *args):
    """Run git in cwd with a fixed identity; return stdout."""
    env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t',
           'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}
    return subprocess.run(['git', *args], cwd=cwd, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def test_shallow_merge_checkout_finds_the_base(tmp_path, monkeypatch):
    """actions/checkout's default fetch-depth 1 checks out the merge commit
    as a shallow boundary, whose parents `git rev-list` does not show; the
    parents are read from the commit object instead."""
    origin = tmp_path / 'origin'
    origin.mkdir()
    _git(origin, 'init', '-q', '-b', 'main')
    def commit(name):
        (origin / name).write_text(name)
        _git(origin, 'add', name)
        _git(origin, 'commit', '-q', '-m', name)

    commit('a')
    _git(origin, 'checkout', '-q', '-b', 'pr')
    commit('p')
    _git(origin, 'checkout', '-q', 'main')
    commit('b')  # the base branch moves after the PR branched off
    head = _git(origin, 'rev-parse', 'pr')
    base = _git(origin, 'rev-parse', 'main')
    _git(origin, 'merge', '-q', '--no-ff', 'pr', '-m', 'merge')
    merge = _git(origin, 'rev-parse', 'HEAD')

    _git(tmp_path, 'clone', '-q', '--depth', '1', origin.as_uri(), 'checkout')
    checkout = tmp_path / 'checkout'
    assert _git(checkout, 'rev-list', '--parents', '-n', '1', merge) == merge

    monkeypatch.chdir(checkout)
    assert _pr_merge_commit_base(merge, head) == base


def test_stacked_merge_checkout_finds_the_base_pr_head(tmp_path, monkeypatch):
    """Real commit objects: PR B's test merge sits on PR A's test merge
    ('Merge <a> into <main>', as GitHub writes it); the base is A's head."""
    repo = tmp_path / 'repo'
    repo.mkdir()
    _git(repo, 'init', '-q', '-b', 'main')
    def commit(name):
        (repo / name).write_text(name)
        _git(repo, 'add', name)
        _git(repo, 'commit', '-q', '-m', name)

    commit('m')
    _git(repo, 'checkout', '-q', '-b', 'feature-a')
    commit('a')
    _git(repo, 'checkout', '-q', '-b', 'feature-b')
    commit('b')
    main, a_head, b_head = (_git(repo, 'rev-parse', r) for r in ('main', 'feature-a', 'feature-b'))
    _git(repo, 'checkout', '-q', '--detach', 'main')
    _git(repo, 'merge', '-q', '--no-ff', a_head, '-m', f'Merge {a_head} into {main}')
    test_merge_a = _git(repo, 'rev-parse', 'HEAD')
    _git(repo, 'merge', '-q', '--no-ff', b_head, '-m', f'Merge {b_head} into {test_merge_a}')
    test_merge_b = _git(repo, 'rev-parse', 'HEAD')

    monkeypatch.chdir(repo)
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)
    assert _pr_merge_commit_base(test_merge_b, b_head, a_head) == a_head
