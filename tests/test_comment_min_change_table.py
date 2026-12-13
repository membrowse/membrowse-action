"""Tests for the PR comment's table with min_change: regions that changed by
less are left out of the table and named below it."""

from membrowse.commands.summary import DEFAULT_TEMPLATE
from membrowse.utils.github_comment import _build_template_context
from membrowse.utils.summary_formatter import (
    ChangeThreshold,
    build_summary_template_context,
    render_jinja2_template,
)


def _target(name, *regions, alerts=None):
    """A summary target whose regions are (name, old used, used)."""
    return {
        'target_name': name,
        'changes_summary': {'changes': {'regions': {'modified': [
            {'name': region, 'used_size': used, 'limit_size': 0, 'old': {'used_size': old}}
            for region, old, used in regions]}}},
        'alerts': alerts or {},
    }


def _increase_alert(region, growth, limit):
    return {'budgets': [{
        'budget_name': 'Increase threshold', 'exceeded_regions': [region],
        'current_usage': {region: growth}, 'limits': {region: limit},
        'exceeded_by': {region: growth - limit}}]}


TARGETS = [
    _target('x10', ('FLASH', 10_000, 10_136)),
    _target('boxer', ('FLASH', 10_000, 10_004)),
    _target('gx10', ('NORFLASH', 10_000, 10_008), ('SDRAM', 20_000, 20_200)),
    _target('c14'),
]


def _context(targets, min_change=None):
    return build_summary_template_context({'data': {'targets': targets}}, min_change)


def _render(targets, min_change=None):
    return render_jinja2_template(str(DEFAULT_TEMPLATE), _context(targets, min_change))


def test_without_min_change_every_change_is_shown():
    """No threshold: every changed region is a row, as before."""
    comment = _render(TARGETS)
    assert '**3 of 4 targets changed**' in comment
    assert '| **boxer** | FLASH |' in comment
    assert '| NORFLASH |' in comment
    assert 'less than' not in comment
    assert 'Unchanged: c14' in comment


def test_small_changes_leave_the_table():
    """Regions below the threshold are not rows; their targets are named."""
    comment = _render(TARGETS, ChangeThreshold(73))
    assert '**2 of 4 targets changed by at least 73 B**' in comment
    assert '| **x10** | FLASH |' in comment
    assert '| **gx10** | SDRAM |' in comment
    assert 'NORFLASH' not in comment
    assert '**boxer**' not in comment
    assert 'Changed by less than 73 B: boxer\n' in comment
    assert 'Unchanged: c14' in comment


def test_percent_threshold():
    """A percentage is of the region's previous usage."""
    comment = _render(TARGETS, ChangeThreshold(1, percent=True))
    assert '**2 of 4 targets changed by at least 1%**' in comment
    assert 'Changed by less than 1%: boxer\n' in comment


def test_region_over_a_limit_stays_in_the_table():
    """A region over a budget limit is a row even below the threshold."""
    targets = [_target('a', ('FLASH', 10_000, 10_008), ('RAM', 5_000, 5_004),
                       alerts=_increase_alert('FLASH', 8, 4))]
    comment = _render(targets, ChangeThreshold(73))
    assert '**1 of 1 target changed by at least 73 B**' in comment
    assert '| **a** | FLASH :warning: |' in comment
    assert '| RAM |' not in comment
    assert 'less than' not in comment


def test_nothing_reaches_the_threshold():
    """An updated comment says that no change reached the threshold."""
    comment = _render(TARGETS[1:], ChangeThreshold(1024))
    assert 'No memory changes of at least 1,024 B.' in comment
    assert 'Changed by less than 1,024 B: boxer, gx10\n' in comment
    assert '| Target |' not in comment


def test_context_fields():
    """Custom templates get the threshold and a flag per region and target,
    and still every changed region."""
    context = _context(TARGETS, ChangeThreshold(73))
    assert context['min_change'] == '73 B'
    by_name = {target['name']: target for target in context['targets']}
    gx10 = by_name['gx10']
    assert [region['reaches_min_change'] for region in gx10['regions']] == [False, True]
    assert gx10['has_significant_changes']
    assert not by_name['boxer']['has_significant_changes']
    assert not by_name['c14']['has_significant_changes']

    context = _context(TARGETS)
    assert context['min_change'] is None
    assert all(region['reaches_min_change']
               for target in context['targets'] for region in target['regions'])


def test_result_files_get_the_same_fields():
    """The comment built from report result files is marked the same way."""
    results = [{
        'target_name': 'boxer', 'pr_number': '1',
        'api_response': {'data': {'changes': {'regions': {'modified': [
            {'name': 'FLASH', 'used_size': 10_004, 'old': {'used_size': 10_000}}]}}}},
    }]
    # pylint: disable=protected-access
    context = _build_template_context(results, ChangeThreshold(73))
    assert context['min_change'] == '73 B'
    assert not context['targets'][0]['has_significant_changes']
