"""Tests for `membrowse summary` exit codes, `python -m membrowse` and the
default PR comment's wording of budget and limit alerts."""

import argparse
import io
import runpy
from unittest import mock

import pytest
import requests

from membrowse.commands import summary
from membrowse.commands.summary import (
    DEFAULT_TEMPLATE, EXIT_NO_REPORT, EXIT_PENDING, run_summary,
)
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


def _run(error, wait=0):
    args = argparse.Namespace(commit_sha='a' * 40, api_key='k', api_url='https://x',
                              json=True, template=None, wait=wait)
    with mock.patch.object(summary.MemBrowseClient, 'get_summary', side_effect=error):
        return run_summary(args)


def test_no_report_has_its_own_exit_code():
    """The API's "No reports found" 404 exits with EXIT_NO_REPORT."""
    assert _run(_http_error(404, '{"error": "No reports found for commit"}')) == EXIT_NO_REPORT


NO_REPORT = _http_error(404, '{"error": "No reports found for commit"}')
PENDING = _http_error(404, '{"error": "Reports for this commit are pending: its uploads wait '
                           'for the report of the build they are based on"}')
STORED = {'success': True, 'data': {'targets': []}}


@pytest.fixture
def clock(monkeypatch):
    """A clock that only sleeping advances; its value is the time slept."""
    now = [0]
    monkeypatch.setattr(summary.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(summary.time, 'sleep', lambda s: now.__setitem__(0, now[0] + s))
    return now


def test_pending_reports_are_waited_for(clock, capsys):
    """The summary is printed once the queued reports are stored."""
    assert _run([PENDING, PENDING, STORED], wait=300) == 0
    assert clock[0] == 60
    assert '"targets"' in capsys.readouterr().out


def test_reports_pending_after_the_wait_have_their_own_exit_code(clock):
    """Not EXIT_NO_REPORT, on which an open change request is dismissed."""
    assert _run(PENDING, wait=100) == EXIT_PENDING
    assert clock[0] == 100
    assert EXIT_PENDING not in (0, 1, EXIT_NO_REPORT)


def test_queued_reports_given_up_are_not_no_report(clock):
    """The commit had uploads, so its build was not skipped."""
    assert _run([PENDING, NO_REPORT], wait=300) == EXIT_PENDING
    assert clock[0] == 30


def test_older_server_does_not_say_which(clock):
    """Servers before the pending answer say "Resource not found" for a commit
    without a report and for a pending one: neither waited for nor taken for
    no report."""
    assert _run(_http_error(404, '{"error": "Resource not found"}'), wait=300) == EXIT_PENDING
    assert clock[0] == 0


@pytest.mark.parametrize('error', [
    _http_error(404, '{"error": "Project not found"}'),
    _http_error(404, '{"error": "Endpoint not found"}'),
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


def test_every_changed_region_is_a_table_row():
    """Targets with different regions share one table; growth is green and
    shrinkage red, as in a git diff, and unchanged targets are named."""
    comment = _render_targets(
        _target('a', ('FLASH', 1_000, 1_024, 4_096), ('CCM', 512, 500, 0)),
        _target('b'))
    assert '**1 of 2 targets changed**' in comment
    # regions are sorted by name
    images = ('https://raw.githubusercontent.com/membrowse/membrowse-action/main/'
              'comment-action/images')
    up = f'<img src="{images}/up.svg" alt="▲" height="10">'
    down = f'<img src="{images}/down.svg" alt="▼" height="10">'
    assert (f'| **a** | CCM | {down} 12 B | 500 B |  |\n'
            f'|  | FLASH | {up} 24 B | 1.00 KB | 25.00% |') in comment
    assert 'Unchanged: b' in comment


@pytest.mark.parametrize('size, text', [
    (1_023, '1023 B'), (1_024, '1.00 KB'), (721_845, '704.93 KB'), (1_352_708, '1.29 MB')])
def test_used_size_unit(size, text):
    """The used size has the unit that fits it."""
    assert f'| {text} |' in _render_targets(_target('a', ('FLASH', 1, size, 0)))


@pytest.mark.parametrize('used, text', [
    (899, '89.90%'),
    (900, ':yellow_circle: 90.00%'),
    (949, ':yellow_circle: 94.90%'),
    (950, ':red_circle: 95.00%'),
    (1_100, ':red_circle: 110.00%')])
def test_nearly_full_regions_are_marked(used, text):
    """Yellow from 90% of the limit, red from 95%."""
    assert f'| {text} |' in _render_targets(_target('a', ('FLASH', 1, used, 1_000)))


@pytest.mark.parametrize('used, text', [
    (0, '0%'),
    (1, '0.01%'),
    (999_999, ':red_circle: 99.99%'),
    (1_000_000, ':red_circle: 100%'),
    (1_000_001, ':red_circle: 100.01%')])
def test_only_empty_and_full_regions_show_0_and_100_percent(used, text):
    """A region that is almost empty or almost full is not rounded to it."""
    assert f'| {text} |' in _render_targets(_target('a', ('FLASH', 5, used, 1_000_000)))


def test_no_target_is_hidden():
    """All targets are in the visible table, the largest change first."""
    comment = _render_targets(*(
        _target(f't{i:02}', (f'R{i}', 1_000, 1_000 + i, 4_000)) for i in range(1, 51)))
    assert '<details>' not in comment
    rows = [line for line in comment.splitlines() if line.startswith('| **')]
    assert len(rows) == 50
    assert rows[0].startswith('| **t50**') and rows[-1].startswith('| **t01**')


def test_summary_prints_on_a_windows_code_page(monkeypatch):
    """The triangles are not in cp1252; the markdown is printed as UTF-8."""
    response = {'success': True, 'data': {'targets': [_target('a', ('FLASH', 1, 2, 0))]}}
    printed = io.BytesIO()
    stdout = io.TextIOWrapper(printed, encoding='cp1252')
    monkeypatch.setattr('sys.stdout', stdout)
    args = argparse.Namespace(commit_sha='abc', api_key='k', api_url='http://x',
                              json=False, template=None, wait=0)
    with mock.patch.object(summary.MemBrowseClient, 'get_summary', return_value=response):
        assert run_summary(args) == 0
    stdout.flush()
    assert 'alt="▲" height="10"> 1 B' in printed.getvalue().decode('utf-8')


def test_target_link_has_the_section_changes_as_tooltip():
    """A line per region, the largest changes first, safe in a table cell."""
    target = _target('a', ('FLASH', 1_000, 1_024, 4_096))
    target['dashboard_url'] = 'https://x/a'
    target['changes_summary']['changes']['sections'] = {'modified': [
        {'name': name, 'region': region, 'size': 100 + delta, 'old': {'size': 100}}
        for name, region, delta in (
            ('.bss', 'RAM', -4), ('.a"|b', 'FLASH', 4), ('.text', 'FLASH', 20),
            *((f'.s{i}', 'FLASH', 1) for i in range(4)))]}
    assert ('| **[a](https://x/a "FLASH: .text +20 B, .a&quot;&#124;b +4 B, .s0 +1 B, '
            '.s1 +1 B, .s2 +1 B, 1 more&#10;RAM: .bss -4 B")** |') in _render_targets(target)


def test_no_changes():
    """Unchanged targets alone say so."""
    assert 'No memory changes.' in _render_targets(_target('a'), _target('b'))
