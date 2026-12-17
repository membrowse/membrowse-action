#!/usr/bin/env python3
"""
Tests for relocatable ELF files (ET_REL: kernel modules, ``.o`` files).

Every section of such a file has address 0. The analyzer gives each one its
own address, so that the report has memory regions and address lookups
(source files and lines) do not mix up sections.
"""

import argparse
import os
import platform
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from elftools.elf.elffile import ELFFile

from membrowse.analysis.relocatable import lay_out_sections
from membrowse.commands.report import (
    add_report_parser, generate_report, run_report, upload_report)

MODULE_COUNT = 4

# One translation unit of the module: code in three sections, and data.
SOURCE = """\
extern int ext(int);
int counter{n} = {n};
int zeros{n}[{n}0];
const int table{n}[4] = {{{n}, 2, 3}};
__attribute__((noinline)) int helper{n}(int x)
{{
    counter{n} += x;
    return ext(x) * {n} + zeros{n}[x & 7];
}}
int func{n}(int x)
{{
    return helper{n}(x) + table{n}[x & 3];
}}
__attribute__((section(".init.text"))) int init{n}(void)
{{
    return func{n}({n});
}}
__attribute__((section(".exit.text"))) void exit{n}(void)
{{
    counter{n} = ext({n});
}}
"""

FUNCTION_LINES = {'helper': 6, 'func': 11, 'init': 15, 'exit': 19}


def _build_module(directory, *flags):
    """Compile the sources and merge them with ``-r``, as kbuild does for a .ko."""
    objects = []
    for n in range(1, MODULE_COUNT + 1):
        source = os.path.join(directory, f'src{n}.c')
        with open(source, 'w', encoding='utf-8') as f:
            f.write(SOURCE.format(n=n))
        objects.append(source[:-2] + '.o')
        subprocess.run(
            ['gcc', '-g', '-O1', '-fno-pie', *flags, '-c', source,
             '-o', objects[-1]], check=True, capture_output=True)
    module = os.path.join(directory, 'module.ko')
    subprocess.run(
        ['gcc', '-r', '-nostdlib', '-no-pie', *flags, *objects, '-o', module],
        check=True, capture_output=True)
    return module


def _alloc_sizes(path, writable):
    """Section name -> size of the SHF_ALLOC sections, as ``size -A`` prints."""
    with open(path, 'rb') as f:
        return {s.name: s['sh_size'] for s in ELFFile(f).iter_sections()
                if s['sh_flags'] & 0x2 and bool(s['sh_flags'] & 0x1) == writable}


@unittest.skipIf(platform.system() == 'Windows', 'native gcc does not produce ELF')
@unittest.skipUnless(shutil.which('gcc'), 'gcc not available')
class TestRelocatableReport(unittest.TestCase):
    """Reports of modules built with gcc."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def _check_layout(self, module, report):
        layout = report['memory_layout']
        self.assertEqual(set(layout), {'Code', 'Data'})
        for region, writable in (('Code', False), ('Data', True)):
            expected = _alloc_sizes(module, writable)
            sections = {s['name']: s['size'] for s in layout[region]['sections']}
            self.assertEqual(sections, expected)
            self.assertEqual(layout[region]['used_size'], sum(expected.values()))

    def _check_lines(self, report):
        symbols = {s['name']: s for s in report['symbols']}
        for n in range(1, MODULE_COUNT + 1):
            for name, line in FUNCTION_LINES.items():
                symbol = symbols[f'{name}{n}']
                with self.subTest(symbol=symbol['name']):
                    self.assertEqual(symbol['source_file'], f'src{n}.c')
                    # The row of the definition or of its opening brace
                    self.assertIn(symbol['source_line'], (line - 1, line, line + 1))
            self.assertEqual(symbols[f'counter{n}']['source_file'], f'src{n}.c')
            self.assertEqual(symbols[f'counter{n}']['source_line'], 2)

    def test_report_without_linker_script(self):
        """Code and Data regions hold every allocated section, debug ones left out."""
        module = _build_module(self.dir)
        report = generate_report(module)
        self.assertEqual(report['file_type'], 'ET_REL')
        self._check_layout(module, report)

    def test_report_with_sections_only_script(self):
        """A script without a MEMORY block (wolfSSL's wolfcrypt.lds) gives the same."""
        module = _build_module(self.dir)
        script = os.path.join(self.dir, 'module.lds')
        with open(script, 'w', encoding='utf-8') as f:
            f.write('SECTIONS\n{\n    .text : { *(.text .text.*) }\n}\n')
        self._check_layout(module, generate_report(module, script))

    def test_source_lines(self):
        """Functions at the same offset of different sections keep their own lines."""
        self._check_lines(generate_report(_build_module(self.dir)))

    def test_source_lines_function_sections(self):
        """The same with a section per function, where most are at offset 0."""
        self._check_lines(generate_report(_build_module(
            self.dir, '-ffunction-sections', '-fdata-sections')))

    def test_elf32(self):
        """32-bit files, which relocate with REL entries on x86."""
        try:
            module = _build_module(self.dir, '-m32')
        except subprocess.CalledProcessError:
            self.skipTest('gcc cannot build 32-bit code')
        report = generate_report(module)
        self._check_layout(module, report)
        self._check_lines(report)

    def test_map_file_is_not_used_for_symbols(self):
        """A map of a relocatable link has no addresses to match symbols by."""
        module = _build_module(self.dir)
        map_file = os.path.join(self.dir, 'module.map')
        with open(map_file, 'w', encoding='utf-8') as f:
            f.write('Linker script and memory map\n\n'
                    '.text           0x0000000000001000     0x1000\n'
                    ' .text          0x0000000000001000     0x1000 wrong.o\n')
        with self.assertLogs('membrowse', level='WARNING') as logs:
            report = generate_report(module, map_file=map_file)
        self.assertIn('relocatable', '\n'.join(logs.output))
        self.assertEqual({s.get('object_file') or '' for s in report['symbols']}, {''})

    def test_lay_out_sections(self):
        """Sections do not overlap, are aligned, and symbols move along."""
        with open(_build_module(self.dir), 'rb') as f:
            original = ELFFile(f)
            laid_out = ELFFile(lay_out_sections(original))
            end = 0
            for before, after in zip(original.iter_sections(), laid_out.iter_sections()):
                if not before['sh_flags'] & 0x2:
                    self.assertEqual(after['sh_addr'], before['sh_addr'])
                    continue
                self.assertGreater(after['sh_addr'], 0)
                self.assertGreaterEqual(after['sh_addr'], end)
                self.assertEqual(after['sh_addr'] % max(after['sh_addralign'], 1), 0)
                end = after['sh_addr'] + after['sh_size']
            for before, after in zip(
                    original.get_section_by_name('.symtab').iter_symbols(),
                    laid_out.get_section_by_name('.symtab').iter_symbols()):
                index = before['st_shndx']
                moved = (laid_out.get_section(index)['sh_addr']
                         if isinstance(index, int) else 0)
                self.assertEqual(after['st_value'], before['st_value'] + moved)


class TestEmptyLayoutUpload(unittest.TestCase):
    """A report without memory regions is not sent."""

    REPORT = {'file_path': 'build/module.ko', 'file_type': 'ET_REL',
              'symbols': [], 'memory_layout': {}}

    def _upload(self, **kwargs):
        client = mock.Mock()
        client.upload_report.return_value = {'success': True, 'data': {}}
        upload_report(self.REPORT, {}, 'target', 'key', client=client, **kwargs)
        return client

    def test_refused(self):
        """The error names the file, and nothing is uploaded."""
        client = mock.Mock()
        with self.assertRaisesRegex(ValueError, r'build/module\.ko.*no memory regions'):
            upload_report(self.REPORT, {}, 'target', 'key', client=client)
        client.upload_report.assert_not_called()

    def test_identical_and_failed_builds_are_sent(self):
        """These reports are empty on purpose."""
        for flag in ('identical', 'build_failed'):
            with self.subTest(flag=flag):
                self._upload(**{flag: True}).upload_report.assert_called_once()

    def test_command_exits_with_error(self):
        """``membrowse report --upload`` exits 1 without contacting the server."""
        parser = argparse.ArgumentParser()
        add_report_parser(parser.add_subparsers())
        with tempfile.NamedTemporaryFile(suffix='.ko') as elf:
            args = parser.parse_args([
                'report', elf.name, '--upload', '--no-git',
                '--api-key', 'key', '--target-name', 'target'])
            with mock.patch('membrowse.commands.report.generate_report',
                            return_value=dict(self.REPORT)), \
                    mock.patch('membrowse.commands.report.MemBrowseClient') as client:
                self.assertEqual(run_report(args), 1)
        client.return_value.upload_report.assert_not_called()


if __name__ == '__main__':
    unittest.main()
