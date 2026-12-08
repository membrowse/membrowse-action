"""Tests for 'membrowse compare' and 'membrowse report --compare'."""

import json
import re
from pathlib import Path

import pytest

from membrowse.analysis.comparison import compare_symbols, normalize_volatile_name
from membrowse.cli import create_parser
from membrowse.commands.compare import run_compare
from membrowse.commands.report import run_report
from membrowse.utils.compare_formatter import format_comparison

FIXTURES = Path(__file__).parent / 'fixtures'


def _symbol(name, address, size, **fields):
    return {'name': name, 'address': address, 'size': size, 'type': 'FUNC',
            'binding': 'GLOBAL', 'section': '.text', 'source_file': 'a.c',
            'archive': '', 'object_file': '', **fields}


def _report(symbols, used, limit=1000):
    return {'machine': 'EM_ARM', 'symbols': symbols, 'memory_layout': {
        'FLASH': {'address': 0, 'limit_size': limit, 'used_size': used,
                  'sections': [{'name': '.text', 'address': 0, 'size': used}]}}}


def _names(symbols):
    return [s['name'] for s in symbols]


class TestCompareSymbols:
    """The platform's matching rules."""

    def test_kinds_of_change(self):
        """Added, removed, resized, and only moved symbols."""
        changes = compare_symbols(
            [_symbol('gone', 0, 8), _symbol('grew', 8, 8), _symbol('same', 16, 8),
             _symbol('shifted', 24, 8)],
            [_symbol('new', 0, 8), _symbol('grew', 8, 12), _symbol('same', 16, 8),
             _symbol('shifted', 28, 8)])
        assert _names(changes.added) == ['new']
        assert _names(changes.removed) == ['gone']
        assert [(s['name'], s['old']) for s in changes.modified] == [('grew', {'size': 8})]
        assert [(s['name'], s['old']) for s in changes.moved] == [('shifted', {'address': 24})]

    def test_unchanged_duplicates_are_matched_first(self):
        """One of two static init() is removed; the other is no change."""
        kept = _symbol('init', 100, 50, source_file='b.c')
        changes = compare_symbols([_symbol('init', 0, 10), kept], [kept])
        assert [s['source_file'] for s in changes.removed] == ['a.c']
        assert not changes.added and not changes.modified and not changes.moved

    @pytest.mark.parametrize('name', ['init', 'table.1'])
    def test_changed_duplicates_are_paired_by_file(self, name):
        """b.c's symbol takes over the address order of the removed one in a.c."""
        new_name = name.replace('.1', '.2')
        changes = compare_symbols(
            [_symbol(name, 0, 10), _symbol(name, 100, 50, source_file='b.c')],
            [_symbol(new_name, 90, 50, source_file='b.c')])
        assert [(s['source_file'], s['size']) for s in changes.removed] == [('a.c', 10)]
        assert [(s['source_file'], s['old']) for s in changes.moved] == [
            ('b.c', {'address': 100})]
        assert not changes.added and not changes.modified

    def test_symbol_in_another_file_is_still_paired(self):
        """Moving a function to another file is no removal."""
        changes = compare_symbols(
            [_symbol('f', 0, 10)], [_symbol('f', 0, 10, source_file='b.c')])
        assert [s['old'] for s in changes.moved] == [{'source_file': 'a.c'}]
        assert not changes.added and not changes.removed

    def test_another_section_is_removed_and_added(self):
        """Moving a function to RAM changes both regions."""
        changes = compare_symbols(
            [_symbol('f', 0, 8)], [_symbol('f', 0x20000000, 8, section='.ramfunc')])
        assert _names(changes.added) == _names(changes.removed) == ['f']

    @pytest.mark.parametrize('old, new', [
        ('crate::f::h0123456789abcdef', 'crate::f::hfedcba9876543210'),
        ('_RNvCs1ab_3foo', '_RNvCs2cd_3foo'),
        ('table.12', 'table.15'),
        ('{"tag":"defmt_info","data":"hi","disambiguator":"1"}',
         '{"tag":"defmt_info","data":"hi","disambiguator":"2"}'),
    ])
    def test_generated_parts_of_names_are_ignored(self, old, new):
        """The same symbol under another hash or number only changed in size."""
        changes = compare_symbols([_symbol(old, 0, 8)], [_symbol(new, 0, 12)])
        assert not changes.added and not changes.removed
        assert [(s['name'], s['old']) for s in changes.modified] == [(new, {'size': 8})]

    def test_ordinary_names_have_no_generated_part(self):
        """Braces alone do not make a defmt symbol."""
        assert normalize_volatile_name('main') is None
        assert normalize_volatile_name('{bad}') is None


class TestFormatComparison:
    """The printed comparison."""

    def test_rows_add_up_to_the_region_change(self):
        """Library changes plus bytes without a symbol."""
        output = format_comparison(
            _report([_symbol('a', 0, 100, archive='x/liba.a'),
                     _symbol('b', 100, 50, archive='x/libb.a')], used=160),
            _report([_symbol('a', 0, 130, archive='x/liba.a'),
                     _symbol('c', 130, 20, archive='x/libc.a')], used=165))
        assert re.search(r'^FLASH +160 +165 +\+5 +16\.0% +16\.5%$', output, re.MULTILINE)
        rows = output.split('FLASH by library\n')[1].split('Symbols\n')[0]
        deltas = dict(re.findall(r'^(\S.*?) +([+-]\d+)$', rows, re.MULTILINE))
        assert deltas == {'libb.a': '-50', 'liba.a': '+30', 'libc.a': '+20',
                          '(no symbol)': '+5'}
        assert '1 added, 1 removed, 1 changed in size' in output

    def test_libraries_match_across_build_directories(self):
        """The same toolchain library under another path is no change."""
        output = format_comparison(
            _report([_symbol('f', 0, 10, archive='/ci/1/libc.a')], used=10),
            _report([_symbol('f', 0, 14, archive='/home/me/libc.a')], used=14))
        assert re.search(r'^libc\.a +\+4$', output, re.MULTILINE)

    def test_groups_by_file_unless_both_have_libraries(self):
        """Otherwise every library would be new."""
        output = format_comparison(
            _report([_symbol('f', 0, 10)], used=10),
            _report([_symbol('f', 0, 14, archive='liba.a')], used=14))
        assert 'FLASH by file' in output
        assert re.search(r'^a\.c +\+4$', output, re.MULTILINE)

    def test_changed_region_size_is_shown(self):
        """Usage in percent changes although no byte did."""
        symbols = [_symbol('f', 0, 100)]
        output = format_comparison(
            _report(symbols, used=100), _report(symbols, used=100, limit=500))
        assert '10.0%     20.0%  size 1,000 -> 500' in output
        assert 'No symbol changed in size.' in output

    def test_no_change(self):
        """Says so instead of printing empty tables."""
        report = _report([_symbol('f', 0, 100)], used=100)
        assert format_comparison(report, report) == (
            'No region changed in size.\n\nNo symbol changed in size.\n')


class TestCommands:
    """Both ways to compare, on two ELFs of the same source."""

    @staticmethod
    def _report_args(elf, *extra):
        return create_parser().parse_args([
            'report', str(FIXTURES / 'tls' / elf), str(FIXTURES / 'tls' / 'tls.ld'), *extra])

    def test_both_commands_print_the_same(self, tmp_path, capsys):
        """--compare may also overwrite the report it compares with."""
        old, new = str(tmp_path / 'old.json'), str(tmp_path / 'new.json')
        assert run_report(self._report_args('tls.elf', '--json-file', old)) == 0
        assert run_report(self._report_args('tls-lld.elf', '--json-file', new)) == 0
        capsys.readouterr()

        assert run_compare(create_parser().parse_args(['compare', old, new])) == 0
        compared = capsys.readouterr().out
        assert re.search(r'^FLASH +60 +124 +\+64 ', compared, re.MULTILINE)

        args = self._report_args('tls-lld.elf', '--compare', old, '--json-file', old)
        assert run_report(args) == 0
        assert capsys.readouterr().out == compared
        assert json.loads(Path(old).read_text(encoding='utf-8')) == json.loads(
            Path(new).read_text(encoding='utf-8'))

    @pytest.mark.parametrize('content', ['not json', '[]', '{"symbols": []}'])
    def test_other_files_are_rejected(self, tmp_path, caplog, content):
        """A file that is not a report is an error, not a traceback."""
        path = tmp_path / 'x.json'
        path.write_text(content, encoding='utf-8')
        assert run_compare(create_parser().parse_args(['compare', str(path), str(path)])) == 1
        assert str(path) in caplog.text

    @pytest.mark.parametrize('option', ['--json', '--upload'])
    def test_compare_is_for_the_text_report(self, caplog, option):
        """--compare replaces the output, so it excludes the others."""
        assert run_report(self._report_args('tls.elf', '--compare', 'x.json', option)) == 1
        assert '--compare cannot be combined' in caplog.text
