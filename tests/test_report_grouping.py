"""Tests for splitting region usage by library or source file."""

import json
import re
from pathlib import Path
from unittest.mock import patch

from membrowse.cli import create_parser
from membrowse.commands.report import run_report
from membrowse.utils.formatter import format_report_human_readable
from membrowse.utils.grouping import RegionGrouper, distinct_names


def _symbol(name, address, size, section='.text', **fields):
    return {'name': name, 'address': address, 'size': size, 'type': 'FUNC',
            'section': section, 'source_file': '', 'archive': '',
            'object_file': '', **fields}


def _report(symbols, sections=(('.text', 0x1000, 100),), machine='EM_ARM'):
    entries = [{'name': n, 'address': a, 'size': s} for n, a, s in sections]
    used = sum(s['size'] for s in entries)
    return {'machine': machine, 'symbols': symbols, 'memory_layout': {
        'FLASH': {'address': 0x1000, 'limit_size': 4096, 'used_size': used,
                  'sections': entries}}}


def _groups(report, group_by=None):
    return RegionGrouper(report, group_by).region_groups(
        report['memory_layout']['FLASH'])


def _table(output, title):
    """Rows of one 'by library' table as {name: bytes}."""
    body = output.split(f'{title}\n', 1)[1].split('\n\n', 2)[1]
    return {m[1]: int(m[2].replace(',', ''))
            for m in re.finditer(r'^(.+?) +([\d,]+) bytes', body, re.MULTILINE)}


def test_groups_by_library_when_there_is_map_data():
    """Archives are summed; an object outside an archive is its own group."""
    report = _report([
        _symbol('a', 0x1000, 10, archive='lib/libx.a', source_file='a.c'),
        _symbol('b', 0x1010, 20, archive='lib/libx.a', source_file='b.c'),
        _symbol('main', 0x1030, 5, object_file='build/main.o', source_file='main.c'),
    ])
    assert _groups(report) == {'libx.a': 30, 'main.o': 5}
    assert _groups(report, 'file') == {'a.c': 10, 'b.c': 20, 'main.c': 5}


def test_groups_by_file_without_map_data():
    """A symbol without debug info has no source file."""
    report = _report([_symbol('a', 0x1000, 10, source_file='a.c'),
                      _symbol('asm', 0x1010, 4)])
    assert _groups(report) == {'a.c': 10, '(unknown)': 4}


def test_aliases_and_thumb_bit_do_not_count_twice():
    """Two names for one function, then an adjacent function."""
    report = _report([
        _symbol('f', 0x1001, 16, archive='liba.a'),
        _symbol('f_alias', 0x1001, 16, archive='liba.a'),
        _symbol('table', 0x1010, 8, archive='libb.a', type='OBJECT'),
    ])
    assert _groups(report) == {'liba.a': 16, 'libb.a': 8}


def test_same_named_libraries_keep_their_paths():
    """Two libcore.a are two groups."""
    report = _report([_symbol('a', 0x1000, 10, archive='x/libcore.a'),
                      _symbol('b', 0x1010, 20, archive='y/libcore.a')])
    assert _groups(report) == {'x/libcore.a': 10, 'y/libcore.a': 20}


def test_initialized_data_counts_where_it_is_stored_and_where_it_runs():
    """.data is listed in both regions; its symbols have the RAM address."""
    report = _report([_symbol('d', 0x20000000, 8, '.data', archive='liba.a')],
                     sections=(('.data', 0x1000, 8),))
    report['memory_layout']['RAM'] = {
        'address': 0x20000000, 'limit_size': 64, 'used_size': 8,
        'sections': [{'name': '.data', 'address': 0x20000000, 'size': 8}]}
    output = format_report_human_readable(report)
    assert _table(output, 'FLASH by library') == {'liba.a': 8}
    assert _table(output, 'RAM by library') == {'liba.a': 8}


def test_rows_add_up_to_the_used_size():
    """Small groups are folded into one row; uncovered bytes get their own."""
    symbols = [_symbol(f's{i}', 0x1000 + 16 * i, 16, archive=f'lib{i:02}.a')
               for i in range(20)]
    report = _report(symbols, sections=(('.text', 0x1000, 330),))

    rows = _table(format_report_human_readable(report), 'FLASH by library')
    assert (rows['(5 more)'], rows['(no symbol)']) == (80, 10)
    assert sum(rows.values()) == 330

    rows = _table(format_report_human_readable(report, show_all_symbols=True),
                  'FLASH by library')
    assert len(rows) == 21
    assert sum(rows.values()) == 330


def test_largest_symbols_are_listed_per_region():
    """Large RAM buffers do not push flash symbols out of the list."""
    symbols = [_symbol(f'buf{i}', 0x20000000 + 100 * i, 100, '.bss', type='OBJECT')
               for i in range(20)] + [_symbol('small_func', 0x1000, 10)]
    report = _report(symbols)
    report['memory_layout']['RAM'] = {
        'address': 0x20000000, 'limit_size': 4096, 'used_size': 2000,
        'sections': [{'name': '.bss', 'address': 0x20000000, 'size': 2000}]}
    flash = format_report_human_readable(report).split(
        'Top 10 Largest Symbols in FLASH')[1].split('RAM by file')[0]
    assert 'small_func' in flash
    assert 'buf' not in flash


def test_files_with_the_same_name_are_separate_rows():
    """The directories that differ are shown, only for names that clash."""
    report = _report([
        _symbol('a', 0x1000, 10, source_file='init.c', source_path='/r/drivers/uart/init.c'),
        _symbol('b', 0x1010, 20, source_file='init.c', source_path='/r/drivers/spi/init.c'),
        _symbol('c', 0x1030, 5, source_file='main.c', source_path='/r/src/main.c'),
    ])
    output = format_report_human_readable(report)
    assert _table(output, 'FLASH by file') == {
        'uart/init.c': 10, 'spi/init.c': 20, 'main.c': 5, '(no symbol)': 65}
    # The symbol table names them the same way
    assert re.search(r'^b .* spi/init\.c', output, re.MULTILINE)


def test_distinct_names_add_directories_until_paths_differ():
    """One path can be the tail of another."""
    assert distinct_names(['/r/a/x/init.c', '/r/b/x/init.c', 'init.c', '/r/m.c']) == {
        '/r/a/x/init.c': 'a/x/init.c', '/r/b/x/init.c': 'b/x/init.c',
        'init.c': 'init.c', '/r/m.c': 'm.c'}


def test_windows_paths_that_differ_in_case_are_one_file():
    """A toolchain can record C:/ and c:/ for the same file."""
    report = _report([
        _symbol('a', 0x1000, 10, source_file='init.c', source_path='C:/r/init.c'),
        _symbol('b', 0x1010, 20, source_file='init.c', source_path='c:/r/init.c')])
    rows = _table(format_report_human_readable(report), 'FLASH by file')
    assert rows['init.c'] == 30


def test_source_paths_come_from_debug_info_and_are_not_uploaded(tmp_path, capsys):
    """Two init.c, each with a static function of the same name."""
    elf = Path(__file__).parent / 'fixtures' / 'same-name' / 'fw.elf'
    json_file = tmp_path / 'report.json'
    args = create_parser().parse_args(['report', str(elf), '--json-file', str(json_file)])
    assert run_report(args) == 0

    rows = _table(capsys.readouterr().out, 'Code by file')
    assert 'uart/init.c' in rows and 'spi/init.c' in rows
    symbols = json.loads(json_file.read_text(encoding='utf-8'))['symbols']
    assert {s['source_file'] for s in symbols if s['name'] == 'setup'} == {'init.c'}
    assert len({s['source_path'] for s in symbols if s['name'] == 'setup'}) == 2

    args = create_parser().parse_args([
        'report', str(elf), '--json-file', str(json_file), '--upload', '--no-git',
        '--api-key', 'k', '--target-name', 't'])
    with patch('membrowse.commands.report._handle_upload_and_alerts', return_value=0) as upload:
        assert run_report(args) == 0
    uploaded = upload.call_args[0][0]['symbols']
    assert uploaded and not any('source_path' in s for s in uploaded)
