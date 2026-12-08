"""Tests for 'membrowse compare' and 'membrowse report --compare'."""

import json
import re
from pathlib import Path

import pytest

from membrowse.analysis.comparison import compare_symbols, normalize_volatile_name
from membrowse.cli import create_parser
from membrowse.commands.compare import run_compare
from membrowse.commands.report import run_report
from membrowse.utils.compare_formatter import (
    _change_bar, compare_reports, format_comparison)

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
        assert re.search(r'^FLASH +160 +165 +\+5 +\[█{6}\+░{33}\] 16\.0% -> 16\.5%$',
                         output, re.MULTILINE)
        rows = output.split('FLASH by library\n')[1].split('Symbols\n')[0]
        deltas = dict(re.findall(r'^(\S.*?) +([+-]\d+)$', rows, re.MULTILINE))
        assert deltas == {'libb.a': '-50', 'liba.a': '+30', 'libc.a': '+20',
                          '(no symbol)': '+5'}
        assert '1 added, 1 removed, 1 changed in size, 0 moved' in output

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

    def test_files_with_the_same_name_are_separate(self):
        """Opposite changes do not cancel out, whatever the build directory."""
        def build(root, uart, spi):
            return _report([
                _symbol('u', 0, uart, source_file='init.c', source_path=f'{root}/uart/init.c'),
                _symbol('s', 50, spi, source_file='init.c', source_path=f'{root}/spi/init.c'),
            ], used=100)
        output = format_comparison(build('/ci/1', 10, 30), build('/home/me', 20, 20))
        assert re.search(r'^uart/init\.c +\+10$', output, re.MULTILINE)
        assert re.search(r'^spi/init\.c +-10$', output, re.MULTILINE)
        assert re.search(r'^u .* uart/init\.c$', output, re.MULTILINE)

    def test_second_file_of_a_name_renames_the_first(self):
        """The file that was there before is no change."""
        uart = _symbol('u', 0, 10, source_file='init.c', source_path='/r/uart/init.c')
        spi = _symbol('s', 10, 5, source_file='init.c', source_path='/r/spi/init.c')
        groups = compare_reports(
            _report([uart], used=10), _report([uart, spi], used=15))['regions'][0]['groups']
        assert groups == [{'name': 'spi/init.c', 'change': 5}]

    def test_same_name_is_one_file_when_a_report_has_no_paths(self):
        """Such as one saved by an older version."""
        old = _report([_symbol('u', 0, 10, source_file='init.c')], used=10)
        new = _report([
            _symbol('u', 0, 10, source_file='init.c', source_path='/r/uart/init.c'),
            _symbol('s', 10, 5, source_file='init.c', source_path='/r/spi/init.c')], used=15)
        assert compare_reports(old, new)['regions'][0]['groups'] == [
            {'name': 'init.c', 'change': 5}]

    def test_lto_objects_are_one_library(self):
        """GCC gives them another name in each build."""
        old, new = (_report([_symbol('f', 0, size, object_file=f'/tmp/{name}.ltrans0.ltrans.o')],
                            used=size) for name, size in (('ccAAAAAA', 10), ('ccBBBBBB', 14)))
        assert compare_reports(old, new)['group_by'] == 'file'
        assert compare_reports(old, new, 'library')['regions'][0]['groups'] == [
            {'name': '(LTO)', 'change': 4}]

    def test_removed_region_has_no_new_limit(self):
        """Also the JSON has all regions, with and without changes."""
        old, new = _report([], used=0), _report([], used=0)
        old['memory_layout']['RAM'] = {
            'address': 5000, 'limit_size': 50, 'used_size': 5, 'sections': []}
        regions = {r['name']: r for r in compare_reports(old, new)['regions']}
        assert regions['FLASH']['change'] == 0
        assert regions['RAM']['change'] == -5
        assert regions['RAM']['old_limit'] == 50 and regions['RAM']['new_limit'] is None
        assert '10.0% -> -  removed region' in format_comparison(old, new)

    def test_changed_region_size_is_shown(self):
        """Usage in percent changes although no byte did."""
        symbols = [_symbol('f', 0, 100)]
        output = format_comparison(
            _report(symbols, used=100), _report(symbols, used=100, limit=500))
        assert '] 10.0% -> 20.0%  size 1,000 -> 500' in output
        assert 'No symbol changed in size.' in output

    @pytest.mark.parametrize('before, after, limit, expected', [
        (500, 750, 1000, '█' * 20 + '+' * 10 + '░' * 10),
        (750, 500, 1000, '█' * 20 + '-' * 10 + '░' * 10),
        (500, 501, 1000, '█' * 20 + '+' + '░' * 19),
        (500, 500, 1000, '█' * 20 + '░' * 20),
        (0, 1000, 1000, '+' * 40),
        (1000, 1001, 1000, '█' * 39 + '+'),
    ])
    def test_change_bar(self, before, after, limit, expected):
        """Small changes stay visible and an overflow stays in the bar."""
        assert _change_bar(before, after, limit) == f'[{expected}]'

    def test_region_without_size_has_no_bar(self):
        """There is nothing to draw it against."""
        assert _change_bar(0, 10, 0) == ''

    def test_no_change(self):
        """Says so instead of printing empty tables."""
        report = _report([_symbol('f', 0, 100)], used=100)
        assert format_comparison(report, report) == (
            'No region changed in size.\n\nNo symbol changed in size.\n\n'
            '0 added, 0 removed, 0 changed in size, 0 moved\n')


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

    def test_json_from_both_commands(self, tmp_path, capsys):
        """The same data, for scripts."""
        old, new = str(tmp_path / 'old.json'), str(tmp_path / 'new.json')
        run_report(self._report_args('tls.elf', '--json-file', old))
        run_report(self._report_args('tls-lld.elf', '--json-file', new))
        capsys.readouterr()
        assert run_compare(create_parser().parse_args(['compare', old, new, '--json'])) == 0
        compared = json.loads(capsys.readouterr().out)
        assert {r['name']: r['change'] for r in compared['regions']}['FLASH'] == 64

        assert run_report(self._report_args('tls-lld.elf', '--compare', old, '--json')) == 0
        assert json.loads(capsys.readouterr().out) == compared

    def test_compare_excludes_upload(self, caplog):
        """The platform does its own comparison."""
        assert run_report(self._report_args('tls.elf', '--compare', 'x.json', '--upload')) == 1
        assert '--compare cannot be combined' in caplog.text
