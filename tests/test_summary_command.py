"""Tests for `membrowse summary` exit codes, `python -m membrowse` and the
default PR comment's wording of budget and limit alerts."""

import argparse
import runpy
from unittest import mock

import pytest
import requests

from membrowse.commands import summary
from membrowse.commands.summary import DEFAULT_TEMPLATE, EXIT_NO_REPORT, run_summary
from membrowse.utils.summary_formatter import (
    build_summary_template_context,
    render_jinja2_template,
)


def test_python_m_membrowse_propagates_the_exit_code():
    """`python -m membrowse` exits with the subcommand's code (the actions
    rely on it to fail on budget alerts and errors)."""
    with mock.patch('membrowse.cli.main', return_value=3), \
            pytest.raises(SystemExit) as exc:
        runpy.run_module('membrowse', run_name='__main__')
    assert exc.value.code == 3


def _http_error(status, body):
    response = requests.Response()
    response.status_code = status
    response._content = body.encode()  # pylint: disable=protected-access
    return requests.exceptions.HTTPError(f"{status} error", response=response)


def _run(error):
    args = argparse.Namespace(commit_sha='a' * 40, api_key='k', api_url='https://x',
                              json=True, template=None)
    with mock.patch.object(summary.MemBrowseClient, 'get_summary', side_effect=error):
        return run_summary(args)


def test_no_report_has_its_own_exit_code():
    """The API's "No reports found" 404 exits with EXIT_NO_REPORT."""
    assert _run(_http_error(404, '{"error": "No reports found for commit"}')) == EXIT_NO_REPORT


@pytest.mark.parametrize('error', [
    _http_error(404, '{"error": "Project not found"}'),
    _http_error(404, '<html>Not Found</html>'),  # e.g. a wrong API URL
    _http_error(500, '{"error": "No reports found for commit"}'),
    requests.exceptions.ConnectionError('refused'),
])
def test_other_errors_exit_1(error):
    """Any other failure is an error, not a missing report."""
    assert _run(error) == 1


def _response(budgets):
    return {'data': {'pr_number': 1, 'targets': [{
        'target_name': 'stm32',
        'changes_summary': {'changes': {'regions': {'modified': []}}},
        'alerts': {'budgets': budgets},
    }]}}


def _render(budgets):
    context = build_summary_template_context(_response(budgets))
    return render_jinja2_template(str(DEFAULT_TEMPLATE), context)


def test_comment_words_limits():
    """An increase threshold is shown as growth; usage alerts as usage."""
    comment = _render([
        {'budget_name': 'Absolute limit', 'exceeded_regions': ['flash'],
         'current_usage': {'flash': 38_084}, 'limits': {'flash': 36_000},
         'exceeded_by': {'flash': 2_084}},
        {'budget_name': 'Increase threshold', 'exceeded_regions': ['sram'],
         'current_usage': {'sram': 1_024}, 'limits': {'sram': 512},
         'exceeded_by': {'sram': 512}},
    ])
    assert 'Memory limits exceeded' in comment and 'Budget alerts' not in comment
    assert 'flash: 38,084 B (limit 36,000 B, exceeded by 2,084 B)' in comment
    assert 'sram: +1,024 B growth (limit 512 B, exceeded by 512 B)' in comment


def test_comment_words_feature_budgets_as_usage():
    """A feature budget named like anything else is shown as usage."""
    comment = _render([{'budget_name': 'ram', 'exceeded_regions': ['RAM'],
                        'current_usage': {'RAM': 5_000}, 'limits': {'RAM': 4_096},
                        'exceeded_by': {'RAM': 904}}])
    assert '*ram*' in comment
    assert 'RAM: 5,000 B (limit 4,096 B, exceeded by 904 B)' in comment


def _target(name, *regions):
    """A summary target whose regions are (name, old used, used, limit)."""
    return {'target_name': name, 'changes_summary': {'changes': {'regions': {'modified': [
        {'name': region, 'used_size': used, 'limit_size': limit, 'old': {'used_size': old}}
        for region, old, used, limit in regions]}}}}


def _render_targets(*targets):
    context = build_summary_template_context({'data': {'targets': list(targets)}})
    return render_jinja2_template(str(DEFAULT_TEMPLATE), context)


def test_few_changed_targets_are_diff_blocks():
    """Each target's block has its own regions as columns."""
    comment = _render_targets(
        _target('a', ('FLASH', 1_000, 1_024, 4_096), ('CCM', 512, 500, 0)),
        _target('b'))
    assert ('```diff\n'
            '             FLASH    CCM\n'
            '- 1,000 B (24.41%)  512 B\n'
            '+ 1,024 B (25.00%)  500 B\n'
            '             +24 B  -12 B\n'
            '```') in comment
    assert '| Target |' not in comment
    assert '1 target unchanged' in comment


def test_many_changed_targets_are_one_table():
    """The largest changes are visible, the rest collapsed, none dropped."""
    comment = _render_targets(*(
        _target(f't{i:02}', (f'R{i}', 1_000, 1_000 + i, 4_000)) for i in range(1, 13)))
    visible, collapsed = comment.split('<details>', 1)
    assert '**12 of 12 targets changed**' in visible
    assert '| **t12** | R12 | +12 B | 1,012 B | 25.3% |' in visible
    assert visible.index('t12') < visible.index('t03')
    assert '**t02**' not in visible
    assert '2 more changed targets' in collapsed and '**t01**' in collapsed
    assert comment.count('```diff') == 10


def test_wide_diffs_wrap():
    """A fourth region starts a second group of columns."""
    comment = _render_targets(_target('a', *((f'R{i}', 1, 2, 0) for i in range(4))))
    assert comment.count('\n- ') == 2


def test_no_changes():
    """Unchanged targets alone say so."""
    assert 'No memory changes.' in _render_targets(_target('a'), _target('b'))
