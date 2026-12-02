"""The comparison base of a pull_request report: the test merge commit's
first parent when the job built it (issue #235)."""

import json
import os
import tempfile
from unittest.mock import patch

from membrowse.utils.git import detect_github_metadata


class TestPullRequestMergeCommitBase:
    """A pull_request job that built GitHub's test merge commit compares
    against the merge commit's first parent (issue #235)."""

    @staticmethod
    def _sha(n):
        """Sha."""
        return f'{n:040x}'

    def _run(self, head_checked_out, merge_parents):
        """detect_github_metadata for a PR whose base moved from B1 to B2."""
        head, b1, b2, merge = self._sha(2), self._sha(11), self._sha(12), self._sha(99)
        event = {'pull_request': {
            'number': 7, 'title': 'x',
            'head': {'sha': head, 'ref': 'feature'},
            'base': {'sha': b1, 'ref': 'main'}}}

        def side_effect(cmd, **_):
            if cmd == ['rev-parse', 'HEAD']:
                return head_checked_out
            if cmd[:3] == ['rev-list', '--parents', '-n']:
                return ' '.join([merge, *merge_parents]) if cmd[-1] == merge else None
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
                    'GITHUB_RUN_ATTEMPT': '1'}), \
                    patch('membrowse.utils.git.run_git_command', side_effect=side_effect):
                return detect_github_metadata(), head, b1, b2, merge
        finally:
            os.unlink(event_path)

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
