#!/usr/bin/env python3
# pylint: disable=too-many-lines
"""Tests for map file parsers (GNU LD and IAR)."""

import unittest
import tempfile
from pathlib import Path

from membrowse.analysis.mapfile import (
    MapFileParser, IARMapFileParser, LLDMapFileParser,
    MapFileResolver, _detect_map_format, OutputSectionFilter
)
from membrowse.analysis.sections import SHF_ALLOC, SectionAnalyzer
from membrowse.core.exceptions import MapFileParseError


MAP_WITH_ARCHIVES = """\
Memory Configuration

Name             Origin             Length             Attributes
FLASH            0x0000000008000000 0x0000000000040000 xr
RAM              0x0000000020000000 0x0000000000010000 xrw
*default*        0x0000000000000000 0xffffffffffffffff

Linker script and memory map

LOAD build/src/main.o
LOAD build/lib/libstm32hal.a

.text           0x0000000008000000       0x100
                0x0000000008000000                . = ALIGN (0x4)
 *(.text)
 .text          0x0000000008000000       0xac libstm32hal.a(stm32_startup.o)
                0x0000000008000000                Reset_Handler
                0x0000000008000020                SystemInit
 .text          0x00000000080000ac       0x34 libapp.a(main.o)
                0x00000000080000ac                main
 .text.startup  0x00000000080000e0       0x10 build/src/init.o
                0x00000000080000e0                system_init
 .glue_7        0x00000000080000f0        0x0 linker stubs
"""

MAP_BARE_OBJECT = """\
Linker script and memory map

 .text          0x0000000008000010       0xac /path/to/build/firmware.o
                0x0000000008000010                interrupt_handler
"""

MAP_WITH_FILL = """\
Linker script and memory map

 *fill*         0x0000000020000408     0x1000
 .text          0x0000000008000010       0xac libfoo.a(bar.o)
                0x0000000008000010                bar_func
"""

MAP_DEBUG_SECTIONS = """\
Linker script and memory map

 .text          0x0000000008000010       0xac libfoo.a(bar.o)
                0x0000000008000010                real_func

.debug_info     0x0000000000000000      0x2fc
 .debug_info    0x0000000000000000      0x2fc libfoo.a(bar.o)
"""

# Non-ALLOC output sections (.debug_*, .comment, .ARM.attributes) list their
# input sections at file offsets, which overlap real addresses. Taken from a
# TinyUSB frdm_kl25z build: usbh.o's .debug_line offset equals board_init's
# Thumb symbol address (0x26b4 | 1).
MAP_DEBUG_OFFSET_COLLIDES = """\
Linker script and memory map

.text           0x0000000000000000     0x5480
 .text.board_init
                0x00000000000026b4      0x13c build/family.o
                0x00000000000026b4                board_init

.ARM.attributes
                0x0000000000000000       0x28
 .ARM.attributes
                0x0000000000000028       0x2c build/usbh.o

.debug_line     0x0000000000000000     0xbe47
 .debug_line    0x00000000000019e1      0xcd4 build/tusb_fifo.o
 .debug_line    0x00000000000026b5     0x2ddd build/usbh.o
OUTPUT(build/firmware.elf elf32-littlearm)
 .debug_line    0x00000000000026b6     0x2ddd build/msc.o

.data_in_ram_with_a_long_output_section_name
                0x0000000020000000       0x10
 .data.counter  0x0000000020000000       0x10 build/main.o
"""

# The ELF that produced MAP_DEBUG_OFFSET_COLLIDES: flash at address 0.
ELF_FLASH_AT_ZERO = {'.text': True, '.data_in_ram_with_a_long_output_section_name': True,
                     '.ARM.attributes': False, '.debug_line': False}

MAP_WITH_COMMON = """\
Linker script and memory map

 .bss           0x0000000020000000      0x100 main.o
 COMMON         0x0000000020000100        0x4 main.o
 COMMON         0x0000000020000104        0x8 libsensor.a(accel.o)
"""

MAP_TWO_LINE_FORMAT = """\
Linker script and memory map

 .text.short    0x0000000008000010       0xac build/main.o
                0x0000000008000010                short_func
 .text.very_long_section_name_that_wraps
                0x00000000080000bc       0x34 build/utils.o
                0x00000000080000bc                long_func
 .text.from_archive
                0x00000000080000f0       0x20 libhal.a(gpio.o)
                0x00000000080000f0                gpio_init
"""

MAP_TWO_LINE_ZERO_ADDRESS = """\
Linker script and memory map

 .text.Reset_Handler
                0x0000000000000000       0x50 build/startup.o
 .text.real
                0x0000000008000100       0x10 build/real.o
"""

MAP_EMPTY = """\
Memory Configuration

Name             Origin             Length             Attributes
"""


class TestMapFileParser(unittest.TestCase):
    """Unit tests for MapFileParser via MapFileResolver.

    The parser returns sorted (start, end, archive, object) ranges; tests
    drive the resolver because that is the consumer-facing API.
    """

    def setUp(self):
        self.parser = MapFileParser()

    def _resolver(self, content):
        return MapFileResolver(ranges=self.parser.parse(content))

    def test_archive_entry_parsed(self):
        """Parse archive entry with library and object file."""
        self.assertEqual(
            self._resolver(MAP_WITH_ARCHIVES).resolve(0x08000000),
            ('libstm32hal.a', 'stm32_startup.o'))

    def test_second_archive_entry(self):
        """Parse second archive entry at different address."""
        self.assertEqual(
            self._resolver(MAP_WITH_ARCHIVES).resolve(0x080000ac),
            ('libapp.a', 'main.o'))

    def test_bare_object_file(self):
        """Parse bare .o file without archive wrapper."""
        self.assertEqual(
            self._resolver(MAP_WITH_ARCHIVES).resolve(0x080000e0),
            ('', 'build/src/init.o'))

    def test_bare_object_absolute_path(self):
        """Parse bare .o file with absolute path."""
        self.assertEqual(
            self._resolver(MAP_BARE_OBJECT).resolve(0x08000010),
            ('', '/path/to/build/firmware.o'))

    def test_linker_stubs_skipped(self):
        """Linker stubs entries do not contribute a range of their own."""
        ranges = self.parser.parse(MAP_WITH_ARCHIVES)
        starts = [r[0] for r in ranges]
        self.assertNotIn(0x080000f0, starts)
        # And 0x080000f0 (the stub address) resolves to nothing — init.o's
        # range [0x080000e0, 0x080000f0) ends just before it.
        self.assertEqual(
            self._resolver(MAP_WITH_ARCHIVES).resolve(0x080000f0),
            ('', ''))

    def test_fill_lines_skipped(self):
        """Fill entries are skipped but real entries are kept."""
        ranges = self.parser.parse(MAP_WITH_FILL)
        starts = [r[0] for r in ranges]
        self.assertNotIn(0x20000408, starts)
        self.assertEqual(
            MapFileResolver(ranges=ranges).resolve(0x08000010),
            ('libfoo.a', 'bar.o'))

    def test_zero_address_debug_sections_skipped(self):
        """Debug sections at address 0 are excluded."""
        ranges = self.parser.parse(MAP_DEBUG_SECTIONS)
        starts = [r[0] for r in ranges]
        self.assertNotIn(0x0, starts)
        self.assertEqual(
            MapFileResolver(ranges=ranges).resolve(0x08000010),
            ('libfoo.a', 'bar.o'))

    def test_empty_map_returns_empty_list(self):
        """Map file with no sections returns empty list."""
        self.assertEqual(self.parser.parse(MAP_EMPTY), [])

    def test_empty_string_returns_empty_list(self):
        """Empty string input returns empty list."""
        self.assertEqual(self.parser.parse(''), [])

    def test_common_section_bare_object(self):
        """COMMON section with bare object file is parsed."""
        self.assertEqual(
            self._resolver(MAP_WITH_COMMON).resolve(0x20000100),
            ('', 'main.o'))

    def test_common_section_archive(self):
        """COMMON section with archive is parsed."""
        self.assertEqual(
            self._resolver(MAP_WITH_COMMON).resolve(0x20000104),
            ('libsensor.a', 'accel.o'))

    def test_first_occurrence_wins(self):
        """When multiple input sections share an address, first one wins."""
        content = """\
Linker script and memory map

 .text          0x0000000008000010       0xac libfirst.a(first.o)
 .text          0x0000000008000010       0x10 libsecond.a(second.o)
"""
        self.assertEqual(
            self._resolver(content).resolve(0x08000010),
            ('libfirst.a', 'first.o'))

    def test_two_line_bare_object(self):
        """Two-line format: section name wraps, continuation has address."""
        self.assertEqual(
            self._resolver(MAP_TWO_LINE_FORMAT).resolve(0x080000bc),
            ('', 'build/utils.o'))

    def test_two_line_archive(self):
        """Two-line format with archive(object) on continuation line."""
        self.assertEqual(
            self._resolver(MAP_TWO_LINE_FORMAT).resolve(0x080000f0),
            ('libhal.a', 'gpio.o'))

    def test_two_line_mixed_with_single_line(self):
        """Single-line entries still work alongside two-line entries."""
        self.assertEqual(
            self._resolver(MAP_TWO_LINE_FORMAT).resolve(0x08000010),
            ('', 'build/main.o'))

    def test_two_line_zero_address_skipped(self):
        """Two-line entries with address 0 are skipped."""
        ranges = self.parser.parse(MAP_TWO_LINE_ZERO_ADDRESS)
        starts = [r[0] for r in ranges]
        self.assertNotIn(0x0, starts)
        self.assertIn(0x08000100, starts)

    def test_interior_symbol_resolves_to_section_object(self):
        """Symbols inside a multi-symbol input section get attributed.

        GNU LD emits one entry per linker INPUT section, not per ELF symbol.
        Compiler-generated CSWTCH tables, anonymous-namespace helpers, and
        constants pools sit at addresses interior to a section; they must
        inherit the section's archive/object instead of going unattributed.
        """
        content = """\
Linker script and memory map

 .text          0x0000000008000010      0x100 libfoo.a(foo.o)
"""
        resolver = self._resolver(content)
        # First byte resolves (was the only working case before).
        self.assertEqual(
            resolver.resolve(0x08000010), ('libfoo.a', 'foo.o'))
        # Interior — previously unattributed.
        self.assertEqual(
            resolver.resolve(0x08000080), ('libfoo.a', 'foo.o'))
        # Last byte before end.
        self.assertEqual(
            resolver.resolve(0x0800010f), ('libfoo.a', 'foo.o'))
        # Just past the end belongs to no range.
        self.assertEqual(resolver.resolve(0x08000110), ('', ''))

    def test_consecutive_wrapped_section_names(self):
        """A section-name-only line followed by another section-name-only
        line (instead of a continuation) must not drop the second entry.

        This can happen when GNU LD emits a wrapped section name whose
        size/address line is missing (e.g. a synthetic entry was filtered
        out) immediately before another wrapped section.
        """
        content = """\
Linker script and memory map

 .text.dropped_no_continuation
 .text.has_continuation
                0x0000000008000200       0x40 libapp.a(main.o)
"""
        resolver = self._resolver(content)
        self.assertEqual(
            resolver.resolve(0x08000200), ('libapp.a', 'main.o'))

    def test_thumb_bit_address_resolves_via_range(self):
        """ARM Thumb-bit-set address (odd) falls inside the function range."""
        content = """\
Linker script and memory map

 .text          0x00000000080000ac       0x34 libapp.a(main.o)
"""
        resolver = self._resolver(content)
        # ELF stores 0x080000ad (Thumb bit), function starts at 0x080000ac;
        # range [0x080000ac, 0x080000e0) contains 0x080000ad.
        self.assertEqual(
            resolver.resolve(0x080000ad), ('libapp.a', 'main.o'))


class TestMapFileParserLto(unittest.TestCase):
    """Objects of link-time optimization."""

    def test_lto_object_names_do_not_depend_on_the_link(self):
        """GCC puts LTO objects in a temporary directory under a random name."""
        for path, expected in (
                ('/tmp/ccHRHnTH.ltrans0.ltrans.o', 'ltrans0.ltrans.o'),
                ('/tmp/ccrx1N13.ltrans12.ltrans.o', 'ltrans12.ltrans.o'),
                ('C:\\Users\\me\\Temp\\ccHRHnTH.ltrans0.ltrans.o', 'ltrans0.ltrans.o'),
                # -save-temps names them after the output file
                ('build/fw.elf.ltrans0.ltrans.o', 'build/fw.elf.ltrans0.ltrans.o')):
            with self.subTest(path=path):
                ranges = MapFileParser().parse(
                    f'.text           0x08000000       0x10\n'
                    f' .text          0x08000000       0x10 {path}\n')
                self.assertEqual(ranges, [(0x08000000, 0x08000010, '', expected)])


class TestMapFileParserMergeSections(unittest.TestCase):
    """SHF_MERGE input sections (.str1.N, .cstN) in GNU LD maps"""

    def test_merge_sections_give_way_to_a_section_at_their_address(self):
        """Merged string/constant sections are listed at the address where
        merging started with their unmerged size: the input section placed
        there owns it, wrapped or not (Meshtastic picow)."""
        content = """\
Linker script and memory map

 .rodata._GLOBAL__sub_I__ZN9__gnu_cxx9__freeresEv.str1.4
                0x1011bd58       0x3c libstdc++.a(eh_alloc.o)
 .rodata.str1.4
                0x1011bd58       0x47 libc.a(libc_a-rand.o)
 .rodata        0x1011bd58       0x60 libc.a(libc_a-mktime.o)
 .rodata._ZL9powerIdlev.part.0.str1.1
                0x100d187e       0x1f src/PowerFSM.cpp.o
 .rodata.CSWTCH.56
                0x100d187e       0x15 src/RedirectablePrint.cpp.o
 .rodata.cst8   0x100d1900        0x8 src/a.o
 .rodata.cst8   0x100d1900        0x8 src/b.o
"""
        resolver = MapFileResolver(ranges=MapFileParser().parse(content))
        self.assertEqual(resolver.resolve(0x1011bd58), ('libc.a', 'libc_a-mktime.o'))
        self.assertEqual(resolver.resolve(0x1011bd88), ('libc.a', 'libc_a-mktime.o'))
        self.assertEqual(resolver.resolve(0x100d187e), ('', 'src/RedirectablePrint.cpp.o'))
        # Among merge sections the first listed still wins
        self.assertEqual(resolver.resolve(0x100d1900), ('', 'src/a.o'))


class TestMapFileParserSkipOutputSections(unittest.TestCase):
    """GNU LD input sections under skipped (non-ALLOC) output sections."""

    EXPECTED = [(0x26b4, 0x26b4 + 0x13c, '', 'build/family.o'),
                (0x20000000, 0x20000010, '', 'build/main.o')]

    def test_skipped_output_sections_do_not_steal_real_addresses(self):
        """Input sections under a skipped (non-ALLOC) output section are
        dropped, so a debug offset equal to a symbol address cannot win.
        The ALLOC ``.text`` at address 0 (flash at 0) is kept."""
        ranges = MapFileParser().parse(
            MAP_DEBUG_OFFSET_COLLIDES, OutputSectionFilter(ELF_FLASH_AT_ZERO))
        self.assertEqual(ranges, self.EXPECTED)
        self.assertEqual(
            MapFileResolver(ranges=ranges).resolve(0x26b5), ('', 'build/family.o'))

    def test_stripped_elf_still_skips_debug_sections(self):
        """After ``strip --strip-debug`` the ELF no longer lists the debug
        sections the map still has; the map's address 0 header decides."""
        stripped = {name: alloc for name, alloc in ELF_FLASH_AT_ZERO.items()
                    if alloc}
        ranges = MapFileParser().parse(
            MAP_DEBUG_OFFSET_COLLIDES, OutputSectionFilter(stripped))
        self.assertEqual(ranges, self.EXPECTED)

    def test_compressed_debug_sections_skipped_by_map_name(self):
        """zlib-gnu renames .debug_line to .zdebug_line in the ELF only."""
        elf = dict(ELF_FLASH_AT_ZERO)
        elf['.zdebug_line'] = elf.pop('.debug_line')
        ranges = MapFileParser().parse(
            MAP_DEBUG_OFFSET_COLLIDES, OutputSectionFilter(elf))
        self.assertEqual(ranges, self.EXPECTED)

    def test_non_header_column0_line_keeps_skipping(self):
        """``OUTPUT(...)`` after ``.debug_line`` is not an output section
        header, so the debug rows after it stay skipped."""
        ranges = MapFileParser().parse(
            MAP_DEBUG_OFFSET_COLLIDES, OutputSectionFilter(ELF_FLASH_AT_ZERO))
        self.assertNotIn(0x26b6, [r[0] for r in ranges])

    def test_non_alloc_section_at_nonzero_address_skipped(self):
        """A script may place ``.comment`` at the location counter; the ELF
        flag wins over the map address."""
        content = """\
.text           0x0000000008000000     0x5480
 .text.f        0x0000000008000000      0x100 build/f.o

.comment        0x0000000008005480       0x33
 .comment       0x0000000008005480       0x33 build/f.o
"""
        ranges = MapFileParser().parse(
            content, OutputSectionFilter({'.text': True, '.comment': False}))
        self.assertEqual(ranges, [(0x08000000, 0x08000100, '', 'build/f.o')])

    def test_wrapped_output_section_without_leading_dot(self):
        """Zephyr names like ``_static_thread_data_area`` wrap without a
        leading dot; they still end the skipped ``.comment`` before them."""
        content = """\
.comment        0x0000000000000000       0x33
 .comment       0x0000000000000000       0x33 build/f.o

_static_thread_data_area
                0x0000000020000100       0x40
 ._static_thread_data.static.t
                0x0000000020000100       0x40 build/thread.o
"""
        ranges = MapFileParser().parse(content, OutputSectionFilter(
            {'.comment': False, '_static_thread_data_area': True}))
        self.assertEqual(
            ranges, [(0x20000100, 0x20000140, '', 'build/thread.o')])

    def test_bare_output_command_is_not_a_wrapped_header(self):
        """``OUTPUT(zephyr.elf)`` with no format has no space, but is not
        an output section name, so the debug rows after it stay skipped."""
        content = """\
.debug_line     0x0000000000000000     0xbe47
 .debug_line    0x0000000000000000      0x100 build/f.o
OUTPUT(zephyr.elf)
 .debug_line    0x0000000000000100      0x100 build/g.o
"""
        ranges = MapFileParser().parse(
            content, OutputSectionFilter({'.debug_line': False}))
        self.assertEqual(ranges, [])

    def test_without_filter_debug_offsets_are_still_parsed(self):
        """No filter keeps the previous behaviour (the collision)."""
        ranges = MapFileParser().parse(MAP_DEBUG_OFFSET_COLLIDES)
        self.assertEqual(
            MapFileResolver(ranges=ranges).resolve(0x26b5), ('', 'build/usbh.o'))


class TestMapFileParserFileField(unittest.TestCase):
    """Unit tests for _parse_file_field static method."""

    def test_archive_with_object(self):
        """Parse archive(object) format."""
        archive, obj = MapFileParser._parse_file_field(  # pylint: disable=protected-access
            'libstm32hal.a(stm32_gpio.o)')
        self.assertEqual(archive, 'libstm32hal.a')
        self.assertEqual(obj, 'stm32_gpio.o')

    def test_archive_with_path(self):
        """Parse archive with absolute path prefix."""
        archive, obj = MapFileParser._parse_file_field(  # pylint: disable=protected-access
            '/usr/lib/libm.a(s_sin.o)')
        self.assertEqual(archive, '/usr/lib/libm.a')
        self.assertEqual(obj, 's_sin.o')

    def test_bare_object(self):
        """Parse bare .o file path."""
        archive, obj = MapFileParser._parse_file_field(  # pylint: disable=protected-access
            'build/src/main.o')
        self.assertEqual(archive, '')
        self.assertEqual(obj, 'build/src/main.o')

    def test_linker_stubs(self):
        """Linker stubs return empty tuple."""
        archive, obj = MapFileParser._parse_file_field(  # pylint: disable=protected-access
            'linker stubs')
        self.assertEqual(archive, '')
        self.assertEqual(obj, '')

    def test_empty_string(self):
        """Empty string returns empty tuple."""
        archive, obj = MapFileParser._parse_file_field(  # pylint: disable=protected-access
            '')
        self.assertEqual(archive, '')
        self.assertEqual(obj, '')

    def test_bare_obj_extension(self):
        """CMake-style .obj suffix is recognized as a bare object file."""
        archive, obj = MapFileParser._parse_file_field(  # pylint: disable=protected-access
            'CMakeFiles/proj.dir/src/main.cpp.obj')
        self.assertEqual(archive, '')
        self.assertEqual(obj, 'CMakeFiles/proj.dir/src/main.cpp.obj')

    def test_archive_with_obj_extension(self):
        """Archive members with .obj suffix are recognized."""
        archive, obj = MapFileParser._parse_file_field(  # pylint: disable=protected-access
            'C:/build/libfoo.a(bar.cpp.obj)')
        self.assertEqual(archive, 'C:/build/libfoo.a')
        self.assertEqual(obj, 'bar.cpp.obj')


class TestMapFileResolver(unittest.TestCase):
    """Unit tests for MapFileResolver."""

    def test_null_resolver_returns_empty(self):
        """Null resolver returns empty tuple for any address."""
        resolver = MapFileResolver.null()
        self.assertEqual(resolver.resolve(0x08000000), ('', ''))

    def test_resolve_known_address(self):
        """Known address resolves to correct archive and object."""
        resolver = MapFileResolver({
            0x08000000: ('libfoo.a', 'foo.o'),
        })
        self.assertEqual(resolver.resolve(0x08000000), ('libfoo.a', 'foo.o'))

    def test_resolve_unknown_address(self):
        """Unknown address returns empty tuple."""
        resolver = MapFileResolver({
            0x08000000: ('libfoo.a', 'foo.o'),
        })
        self.assertEqual(resolver.resolve(0xDEADBEEF), ('', ''))

    def test_resolve_thumb_address(self):
        """ARM Thumb functions have bit 0 set in ELF st_value."""
        resolver = MapFileResolver({
            0x080000ac: ('libapp.a', 'main.o'),
        })
        # ELF stores 0x080000ad (Thumb bit set), map file has 0x080000ac
        self.assertEqual(
            resolver.resolve(0x080000ad), ('libapp.a', 'main.o'))

    def test_resolve_exact_match_preferred_over_thumb(self):
        """Exact address match takes priority over Thumb-bit fallback."""
        resolver = MapFileResolver({
            0x080000ac: ('libfoo.a', 'foo.o'),
            0x080000ad: ('libbar.a', 'bar.o'),
        })
        self.assertEqual(
            resolver.resolve(0x080000ad), ('libbar.a', 'bar.o'))

    def test_from_file(self):
        """Load and resolve from a map file on disk."""
        with tempfile.TemporaryDirectory() as tmpdir:
            map_path = Path(tmpdir) / 'test.map'
            map_path.write_text(MAP_WITH_ARCHIVES, encoding='utf-8')
            resolver = MapFileResolver.from_file(str(map_path))
        self.assertEqual(
            resolver.resolve(0x08000000),
            ('libstm32hal.a', 'stm32_startup.o')
        )

    def test_from_file_skips_output_sections(self):
        """from_file() forwards the section filter to the GNU LD parser."""
        with tempfile.TemporaryDirectory() as tmpdir:
            map_path = Path(tmpdir) / 'debug.map'
            map_path.write_text(MAP_DEBUG_OFFSET_COLLIDES, encoding='utf-8')
            resolver = MapFileResolver.from_file(
                str(map_path), OutputSectionFilter(ELF_FLASH_AT_ZERO))
        self.assertEqual(resolver.resolve(0x26b5), ('', 'build/family.o'))

    def test_from_file_skips_lld_output_sections(self):
        """from_file() forwards the section filter to the LLD parser."""
        with tempfile.TemporaryDirectory() as tmpdir:
            map_path = Path(tmpdir) / 'debug.map'
            map_path.write_text(LLD_MAP_DEBUG_OFFSET_COLLIDES, encoding='utf-8')
            resolver = MapFileResolver.from_file(
                str(map_path), OutputSectionFilter({'.text': True}))
        self.assertEqual(resolver.resolve(0xf0), ('', 'real.o'))

    def test_from_file_missing_raises(self):
        """Missing map file raises MapFileParseError."""
        with self.assertRaises(MapFileParseError):
            MapFileResolver.from_file('/nonexistent/path/to.map')

    def test_from_file_resolves_thumb_address(self):
        """End-to-end: from_file() builds a range-backed resolver that
        resolves a Thumb-bit-set address (odd) into the function's range."""
        content = """\
Linker script and memory map

 .text          0x00000000080000ac       0x34 libapp.a(main.o)
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            map_path = Path(tmpdir) / 'thumb.map'
            map_path.write_text(content, encoding='utf-8')
            resolver = MapFileResolver.from_file(str(map_path))
        self.assertEqual(
            resolver.resolve(0x080000ad), ('libapp.a', 'main.o'))

    def test_from_file_with_test_firmware_map(self):
        """Parse the existing test fixture map file."""
        map_path = Path(__file__).parent / 'test_firmware.map'
        if not map_path.exists():
            self.skipTest('test_firmware.map fixture not found')
        resolver = MapFileResolver.from_file(str(map_path))
        # The fixture uses bare .o paths, so archive should be empty
        # and at least some addresses should resolve
        archive, obj = resolver.resolve(0x08000010)
        self.assertEqual(archive, '')
        self.assertTrue(obj.endswith('.o'),
                        f"Expected .o file, got {obj!r}")


# ============================================================
# IAR map file test fixtures and tests
# ============================================================

IAR_MAP_BASIC = """\
###############################################################################
#
# IAR ELF Linker V9.30.1 for ARM                 02/Mar/2026  10:00:00
#
###############################################################################

*******************************************************************************
*** PLACEMENT SUMMARY
***

"A1":  place at 0x00000000 { ro section .intvec };
"P1":  place in [from 0x00000000 to 0x0001ffff] { ro };
"P2":  place in [from 0x20000000 to 0x20001fff] { rw, block CSTACK };

  Section          Kind        Address    Size  Object
  -------          ----        -------    ----  ------
"A1":                                      0xe0
  .intvec          ro code  0x00000000    0xe0  startup.o [1]
                          - 0x000000e0    0xe0

"P1":                                    0x2000
  .text            ro code  0x000000e0  0x1000  main.o [1]
  .text            ro code  0x000010e0   0x200  uart.o [1]
  .text            ro code  0x000012e0    0x80  sprintf.o [3]
  .text            ro code  0x00001360    0x40  ABImemcpy.o [5]
  .rodata          const    0x000013a0   0x100  main.o [1]
                          - 0x000014a0  0x13c0

"P2":                                     0x400
  .bss             zero     0x20000000   0x200  main.o [1]
  .bss             zero     0x20000200   0x100  uart.o [1]
                          - 0x20000300   0x300

*******************************************************************************
*** MODULE SUMMARY
***

    Module            ro code  ro data  rw data
    ------            -------  -------  -------
C:\\Project\\Debug\\Obj: [1]
    main.o              4 096      256      512
    startup.o             224
    uart.o                512               256
    -------------------------------------------
    Total:              4 832      256      768

command line: [2]
    -------------------------------------------
    Total:

dl7M_tlf.a: [3]
    sprintf.o               128
    -------------------------------------------
    Total:                  128

m7M_tl.a: [4]
    -------------------------------------------
    Total:

rt7M_tl.a: [5]
    ABImemcpy.o              64
    -------------------------------------------
    Total:                   64

*******************************************************************************
*** ENTRY LIST
***

Entry                Address   Size  Type      Object
-----                -------   ----  ----      ------
main              0x000000e1  0x100  Code  Gb  main.o [1]
"""

IAR_MAP_NO_LIBRARIES = """\
*******************************************************************************
*** PLACEMENT SUMMARY
***

  Section          Kind        Address    Size  Object
  -------          ----        -------    ----  ------
"P1":                                     0x100
  .text            ro code  0x00000100    0x80  main.o [1]
  .text            ro code  0x00000180    0x40  led.o [1]

*******************************************************************************
*** MODULE SUMMARY
***

    Module            ro code
    ------            -------
C:\\Project\\Obj: [1]
    led.o                  64
    main.o                128
    -----------------------
    Total:                192
"""

IAR_MAP_EMPTY = """\
*******************************************************************************
*** PLACEMENT SUMMARY
***

  Section          Kind        Address    Size  Object
  -------          ----        -------    ----  ------

*******************************************************************************
*** MODULE SUMMARY
***
"""


class _FakeSection:  # pylint: disable=too-few-public-methods
    """Minimal pyelftools section: a name and sh_flags."""

    def __init__(self, name, flags):
        self.name = name
        self._flags = flags

    def __getitem__(self, key):
        assert key == 'sh_flags'
        return self._flags


class _FakeELF:  # pylint: disable=too-few-public-methods
    """Minimal pyelftools ELFFile: iter_sections() only."""

    def __init__(self, sections):
        self._sections = sections

    def iter_sections(self):
        """Yield the fake sections."""
        return iter(self._sections)


class TestOutputSectionFilter(unittest.TestCase):
    """OutputSectionFilter combines the ELF's flags with the map address."""

    def test_section_alloc_flags_from_elf(self):
        """SectionAnalyzer reports every named section with its ALLOC flag."""
        elf = _FakeELF([_FakeSection('', 0),
                        _FakeSection('.text', SHF_ALLOC),
                        _FakeSection('.bss', SHF_ALLOC),
                        _FakeSection('.debug_line', 0),
                        _FakeSection('.ARM.attributes', 0)])
        self.assertEqual(SectionAnalyzer(elf).section_alloc_flags(),
                         {'.text': True, '.bss': True,
                          '.debug_line': False, '.ARM.attributes': False})

    def test_skip_rules(self):
        """ELF flag wins when known; otherwise address 0 means non-ALLOC."""
        flt = OutputSectionFilter({'.text': True, '.comment': False})
        self.assertFalse(flt.skip('.text', 0))
        self.assertFalse(flt.skip('.text', 0x08000000))
        self.assertTrue(flt.skip('.comment', 0))
        self.assertTrue(flt.skip('.comment', 0x08005480))
        self.assertTrue(flt.skip('.debug_line', 0))
        self.assertFalse(flt.skip('.orphan', 0x20000000))
        self.assertFalse(flt.skip('.debug_macinfo', None))


class TestIARMapFileParser(unittest.TestCase):
    """Unit tests for IAR map parsing via MapFileResolver.

    The parser returns sorted (start, end, archive, object) ranges; tests
    drive the resolver because that is the consumer-facing API.
    """

    def setUp(self):
        self.parser = IARMapFileParser()
        self.resolver = MapFileResolver(
            ranges=self.parser.parse(IAR_MAP_BASIC))

    def test_project_object_parsed(self):
        """Project object file is parsed with empty archive."""
        archive, obj = self.resolver.resolve(0xe0)
        self.assertEqual(archive, '')
        self.assertEqual(obj, 'main.o')

    def test_library_object_parsed(self):
        """Library object is parsed with correct archive name."""
        archive, obj = self.resolver.resolve(0x12e0)
        self.assertEqual(archive, 'dl7M_tlf.a')
        self.assertEqual(obj, 'sprintf.o')

    def test_runtime_library_parsed(self):
        """Runtime library object is parsed with correct archive."""
        archive, obj = self.resolver.resolve(0x1360)
        self.assertEqual(archive, 'rt7M_tl.a')
        self.assertEqual(obj, 'ABImemcpy.o')

    def test_bss_section_parsed(self):
        """BSS section entries are parsed correctly."""
        archive, obj = self.resolver.resolve(0x20000000)
        self.assertEqual(archive, '')
        self.assertEqual(obj, 'main.o')

    def test_rodata_section_parsed(self):
        """Read-only data section entries are parsed correctly."""
        archive, obj = self.resolver.resolve(0x13a0)
        self.assertEqual(archive, '')
        self.assertEqual(obj, 'main.o')

    def test_zero_address_skipped(self):
        """Entries at address 0 are excluded from the parsed ranges.

        IAR_MAP_BASIC has ``.intvec ro code 0x0 0xe0 startup.o``; if not
        skipped this would create a [0, 0xe0) range that swallows the
        first 0xe0 bytes of address space.
        """
        ranges = self.parser.parse(IAR_MAP_BASIC)
        starts = [r[0] for r in ranges]
        self.assertNotIn(0x0, starts)
        # And the resolver agrees that 0x50 (inside the would-be range)
        # is unattributed.
        self.assertEqual(self.resolver.resolve(0x50), ('', ''))

    def test_no_libraries(self):
        """Map with no library archives parses project objects."""
        resolver = MapFileResolver(
            ranges=self.parser.parse(IAR_MAP_NO_LIBRARIES))
        archive, obj = resolver.resolve(0x100)
        self.assertEqual(archive, '')
        self.assertEqual(obj, 'main.o')

    def test_empty_placement(self):
        """Empty placement summary returns empty range list."""
        result = self.parser.parse(IAR_MAP_EMPTY)
        self.assertEqual(result, [])

    def test_total_entries(self):
        """Correct total number of ranges parsed from basic fixture."""
        result = self.parser.parse(IAR_MAP_BASIC)
        # startup at 0 skipped, rest: main.o(.text), uart.o(.text),
        # sprintf.o, ABImemcpy.o, main.o(.rodata), main.o(.bss), uart.o(.bss)
        self.assertEqual(len(result), 7)

    def test_ranges_sorted_by_start(self):
        """Parsed ranges are sorted by start address."""
        result = self.parser.parse(IAR_MAP_BASIC)
        starts = [r[0] for r in result]
        self.assertEqual(starts, sorted(starts))

    def test_first_occurrence_wins(self):
        """When same start address appears twice, first one wins."""
        content = """\
*** PLACEMENT SUMMARY
***

  Section          Kind        Address    Size  Object
  .text            ro code  0x00001000    0x80  first.o [1]
  .text            ro code  0x00001000    0x40  second.o [1]

*** MODULE SUMMARY
***

project: [1]
"""
        resolver = MapFileResolver(ranges=self.parser.parse(content))
        _, obj = resolver.resolve(0x1000)
        self.assertEqual(obj, 'first.o')

    def test_digit_separator_in_address(self):
        """IAR may use ' as digit separator in addresses (e.g. 0x800'0130)."""
        content = """\
*** PLACEMENT SUMMARY
***

  Section          Kind        Address    Size  Object
  .text            ro code   0x800'0130  0x10c6  xprintffull.o [2]
  .rodata          const     0x800'145e     0x2  xlocale_c.o [2]

*******************************************************************************
*** MODULE SUMMARY
***

dl7M_tlf.a: [2]
"""
        resolver = MapFileResolver(ranges=self.parser.parse(content))
        self.assertEqual(
            resolver.resolve(0x8000130),
            ('dl7M_tlf.a', 'xprintffull.o'))
        self.assertEqual(
            resolver.resolve(0x800145e),
            ('dl7M_tlf.a', 'xlocale_c.o'))

    def test_alignment_column_present(self):
        """Newer IAR (EWARM 8+) emits an Alignment column between Address and Size."""
        content = """\
*** PLACEMENT SUMMARY
***

  Section          Kind        Address  Alignment    Size  Object
  -------          ----        -------  ---------    ----  ------
    .text          ro code  0x00003018          4   0x128  app.o [1]
    .rodata        const    0x000046fc          4    0x20  data.o [2]

*******************************************************************************
*** MODULE SUMMARY
***

project: [1]

libfoo.a: [2]
"""
        resolver = MapFileResolver(ranges=self.parser.parse(content))
        self.assertEqual(resolver.resolve(0x3018), ('', 'app.o'))
        self.assertEqual(resolver.resolve(0x3100), ('', 'app.o'))
        self.assertEqual(resolver.resolve(0x46fc), ('libfoo.a', 'data.o'))

    def test_wrapped_section_name(self):
        """Long section names wrap to their own line; data follows on the next."""
        content = """\
*** PLACEMENT SUMMARY
***

  Section          Kind        Address  Alignment    Size  Object
  -------          ----        -------  ---------    ----  ------
    .very_long_section_name_that_wraps
                   const    0x00002800          4    0x40  startup.o [1]
    .text          ro code  0x00002840          4    0x70  main.o [1]

*******************************************************************************
*** MODULE SUMMARY
***

project: [1]
"""
        resolver = MapFileResolver(ranges=self.parser.parse(content))
        self.assertEqual(resolver.resolve(0x2800), ('', 'startup.o'))
        self.assertEqual(resolver.resolve(0x2820), ('', 'startup.o'))
        self.assertEqual(resolver.resolve(0x2840), ('', 'main.o'))


class TestIARRangeAttribution(unittest.TestCase):
    """Tests verifying interior-symbol attribution via range lookup.

    IAR's PLACEMENT SUMMARY emits one entry per object's contribution to
    a section. Each contribution can span thousands of bytes containing
    many ELF symbols. Range-based lookup must attribute every interior
    symbol, not just the one at the section start.
    """

    # Three library contributions with realistic sizes, plus a BSS region.
    _MAP = """\
*******************************************************************************
*** PLACEMENT SUMMARY
***

  Section          Kind        Address        Size  Object
  -------          ----        -------        ----  ------
  .text            ro code  0x08001000      0x4000  gpio.o [3]
  .text            ro code  0x08005000      0x2000  flash.o [4]
  .text            ro code  0x08007000      0x1000  task.o [5]
  .bss             zero     0x20000000       0x400  main.o [1]

*******************************************************************************
*** MODULE SUMMARY
***

C:\\Project\\Debug\\Obj: [1]

libhal.a: [3]

libfs.a: [4]

librtos.a: [5]

*******************************************************************************
"""

    def setUp(self):
        self.resolver = MapFileResolver(
            ranges=IARMapFileParser().parse(self._MAP))

    def test_section_start_resolves(self):
        """Symbol at exact section start is attributed."""
        self.assertEqual(
            self.resolver.resolve(0x08001000),
            ('libhal.a', 'gpio.o'))

    def test_interior_address_resolves(self):
        """Symbol deep inside a section is attributed (was the bug)."""
        # 0x08001241 is well inside gpio.o's [0x08001000, 0x08005000) range.
        self.assertEqual(
            self.resolver.resolve(0x08001241),
            ('libhal.a', 'gpio.o'))

    def test_address_just_before_end_resolves(self):
        """Symbol at last byte of section is attributed."""
        self.assertEqual(
            self.resolver.resolve(0x08004fff),
            ('libhal.a', 'gpio.o'))

    def test_end_address_belongs_to_next_section(self):
        """Half-open [start, end): end address belongs to the next range."""
        # 0x08005000 is end of gpio.o and start of flash.o.
        self.assertEqual(
            self.resolver.resolve(0x08005000),
            ('libfs.a', 'flash.o'))

    def test_thumb_bit_inside_range(self):
        """Thumb-bit-set symbol address inside a section is attributed."""
        # 0x08001001 is inside gpio.o range; bit 0 set is irrelevant for
        # range lookup since 0x08001001 is itself in [0x08001000, 0x08005000).
        self.assertEqual(
            self.resolver.resolve(0x08001001),
            ('libhal.a', 'gpio.o'))

    def test_multi_section_attribution(self):
        """Different libraries' interior symbols resolve to different archives."""
        # One deep-interior probe per library.
        self.assertEqual(
            self.resolver.resolve(0x080023a9)[0], 'libhal.a')
        self.assertEqual(
            self.resolver.resolve(0x08006401)[0], 'libfs.a')
        self.assertEqual(
            self.resolver.resolve(0x08007800)[0], 'librtos.a')

    def test_bss_interior_resolves(self):
        """Interior addresses in RAM/.bss ranges are attributed."""
        self.assertEqual(
            self.resolver.resolve(0x20000200),
            ('', 'main.o'))

    def test_address_below_first_range_misses(self):
        """Address before the first range returns empty."""
        self.assertEqual(self.resolver.resolve(0x08000000), ('', ''))

    def test_address_above_last_range_misses(self):
        """Address past all ranges returns empty."""
        self.assertEqual(self.resolver.resolve(0x09000000), ('', ''))

    def test_gap_between_ranges_misses(self):
        """Address in a gap between two ranges returns empty."""
        # task.o ends at 0x08008000; .bss starts at 0x20000000.
        self.assertEqual(self.resolver.resolve(0x10000000), ('', ''))

    def test_zero_size_entry_skipped(self):
        """Zero-size PLACEMENT entries are not emitted as ranges."""
        content = """\
*** PLACEMENT SUMMARY
***

  Section          Kind        Address    Size  Object
  .text            ro code  0x00001000     0x0  empty.o [1]
  .text            ro code  0x00002000   0x100  real.o [1]

*** MODULE SUMMARY
***

project: [1]
"""
        ranges = IARMapFileParser().parse(content)
        starts = [r[0] for r in ranges]
        self.assertNotIn(0x1000, starts)
        self.assertIn(0x2000, starts)


class TestIARModuleSummary(unittest.TestCase):
    """Unit tests for IAR MODULE SUMMARY parsing."""

    def test_library_group_mapping(self):
        """Library groups map to correct archive names."""
        parser = IARMapFileParser()
        groups = parser._parse_module_summary(IAR_MAP_BASIC)  # pylint: disable=protected-access
        self.assertEqual(groups['3'], 'dl7M_tlf.a')
        self.assertEqual(groups['5'], 'rt7M_tl.a')

    def test_project_dir_maps_to_empty(self):
        """Project directory group maps to empty string."""
        parser = IARMapFileParser()
        groups = parser._parse_module_summary(IAR_MAP_BASIC)  # pylint: disable=protected-access
        self.assertEqual(groups['1'], '')

    def test_command_line_group(self):
        """Command line group maps to empty string."""
        parser = IARMapFileParser()
        groups = parser._parse_module_summary(IAR_MAP_BASIC)  # pylint: disable=protected-access
        # "command line: [2]" doesn't end with .a
        self.assertEqual(groups['2'], '')


class TestDetectMapFormat(unittest.TestCase):
    """Unit tests for format auto-detection."""

    def test_detect_gnu_ld(self):
        """GNU LD map file detected correctly."""
        self.assertEqual(_detect_map_format(MAP_WITH_ARCHIVES), 'gnu_ld')

    def test_detect_iar_by_placement_summary(self):
        """IAR format detected by PLACEMENT SUMMARY marker."""
        self.assertEqual(_detect_map_format(IAR_MAP_BASIC), 'iar')

    def test_detect_iar_by_linker_header(self):
        """IAR format detected by linker header string."""
        content = "# IAR ELF Linker V9.30\n"
        self.assertEqual(_detect_map_format(content), 'iar')

    def test_detect_empty_defaults_to_gnu_ld(self):
        """Empty content defaults to GNU LD format."""
        self.assertEqual(_detect_map_format(''), 'gnu_ld')

    def test_from_file_auto_detects_iar(self):
        """Auto-detect IAR format when loading from file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            map_path = Path(tmpdir) / 'test.map'
            map_path.write_text(IAR_MAP_BASIC, encoding='utf-8')
            resolver = MapFileResolver.from_file(str(map_path))
        # Should have parsed the IAR content correctly
        self.assertEqual(
            resolver.resolve(0x12e0),
            ('dl7M_tlf.a', 'sprintf.o')
        )


# ============================================================
# LLD map file test fixtures and tests
# ============================================================

LLD_MAP_BASIC = """\
             VMA              LMA     Size Align Out     In      Symbol
             2e0              2e0       1c     1 .interp
             2e0              2e0       1c     1         <internal>:(.interp)
             2fc              2fc       20     4 .note.ABI-tag
             2fc              2fc       20     4         /usr/lib/gcc/Scrt1.o:(.note.ABI-tag)
             2fc              2fc       20     1                 __abi_tag
           31000            31000     882a5  4096 .rodata
           314fc            314fc       10     4         CMakeFiles/app.dir/main.c.o:(.rodata.foo)
          1180ec           1180ec       18     1         /home/user/.rustup/lib/libcompiler_builtins.rlib(compiler_builtins.rcgu.o):(.eh_frame+0x18)
           32a64            32a64      298     4         <internal>:(.rodata.cst4)
          200000           200000       40     4         build/libhal.a(gpio.o):(.text.gpio_init)
          300000           300000       20     4         build/util.o:(.text.helper+0x4)
"""

LLD_MAP_FIRST_WINS = """\
             VMA              LMA     Size Align Out     In      Symbol
            1000             1000       10     4 .text
            1000             1000       10     4         first.o:(.text)
            1000             1000       10     4         second.o:(.text)
"""

LLD_MAP_ZERO_ADDRESS = """\
             VMA              LMA     Size Align Out     In      Symbol
               0                0        0     1 .foo
               0                0        0     1         synthetic.o:(.foo)
            1000             1000       10     4 .text
            1000             1000       10     4         real.o:(.text)
"""

# LLD prints non-ALLOC input sections at their offset within the output
# section, so only the first .debug_abbrev row is at 0; the second (0xeb)
# overlaps real.o's .text on a flash-at-0 target.
LLD_MAP_DEBUG_OFFSET_COLLIDES = """\
             VMA              LMA     Size Align Out     In      Symbol
               0                0      200     4 .text
              e0                0       20     4         real.o:(.text)
               0                0      1e4     1 .debug_abbrev
               0                0       eb     1         foo.o:(.debug_abbrev)
              eb                0       f9     1         bar.o:(.debug_abbrev)
            1000             1000       10     4 .data
            1000             1000       10     4         real.o:(.data)
"""

LLD_MAP_EMPTY = """\
             VMA              LMA     Size Align Out     In      Symbol
"""

# Input-section rows with non-standard separator widths between the align
# column and the file reference.  Classification must be by ':(' delimiter,
# not by counting spaces.
LLD_MAP_NONSTANDARD_SPACING = """\
             VMA              LMA     Size Align Out     In      Symbol
            1000             1000       10     4   odd_spacing.o:(.text)
            2000             2000       20     4                    wider_spacing.o:(.data)
"""


class TestLLDMapFileParser(unittest.TestCase):
    """Unit tests for LLDMapFileParser via MapFileResolver."""

    def setUp(self):
        self.parser = LLDMapFileParser()

    def _resolver(self, content):
        return MapFileResolver(ranges=self.parser.parse(content))

    def test_non_alloc_output_sections_skipped(self):
        """Debug input sections at offsets > 0 do not steal real addresses."""
        ranges = self.parser.parse(LLD_MAP_DEBUG_OFFSET_COLLIDES,
                                   OutputSectionFilter({'.text': True}))
        self.assertEqual(ranges, [(0xe0, 0x100, '', 'real.o'),
                                  (0x1000, 0x1010, '', 'real.o')])

    def test_without_filter_debug_offsets_are_still_parsed(self):
        """No filter keeps the previous behaviour (the collision)."""
        self.assertEqual(
            self._resolver(LLD_MAP_DEBUG_OFFSET_COLLIDES).resolve(0xf0),
            ('', 'bar.o'))

    def test_bare_object_parsed(self):
        """Bare .o input section is parsed with empty archive."""
        self.assertEqual(
            self._resolver(LLD_MAP_BASIC).resolve(0x2fc),
            ('', '/usr/lib/gcc/Scrt1.o'))

    def test_rlib_archive_parsed(self):
        """Rust .rlib archive is recognized and path is kept in full."""
        self.assertEqual(
            self._resolver(LLD_MAP_BASIC).resolve(0x1180ec),
            ('/home/user/.rustup/lib/libcompiler_builtins.rlib',
             'compiler_builtins.rcgu.o'))

    def test_dot_a_archive_parsed(self):
        """Traditional .a archive is parsed correctly."""
        self.assertEqual(
            self._resolver(LLD_MAP_BASIC).resolve(0x200000),
            ('build/libhal.a', 'gpio.o'))

    def test_internal_entries_skipped(self):
        """<internal>:(...) synthetic rows produce no ranges of their own."""
        starts = [r[0] for r in self.parser.parse(LLD_MAP_BASIC)]
        self.assertNotIn(0x2e0, starts)
        self.assertNotIn(0x32a64, starts)

    def test_output_section_rows_ignored(self):
        """Output section rows (1-space separator) produce no ranges."""
        starts = [r[0] for r in self.parser.parse(LLD_MAP_BASIC)]
        # 0x31000 is the ".rodata" output section; no input entry sits here.
        self.assertNotIn(0x31000, starts)

    def test_symbol_rows_ignored(self):
        """Symbol rows produce no ranges on their own.

        At 0x2fc the input-section entry wins (bare Scrt1.o); the following
        symbol row "__abi_tag" must not overwrite or add anything.
        """
        self.assertEqual(
            self._resolver(LLD_MAP_BASIC).resolve(0x2fc)[1],
            '/usr/lib/gcc/Scrt1.o')

    def test_zero_address_skipped(self):
        """Entries at address 0 are excluded."""
        starts = [r[0] for r in self.parser.parse(LLD_MAP_ZERO_ADDRESS)]
        self.assertNotIn(0x0, starts)
        self.assertIn(0x1000, starts)

    def test_first_occurrence_wins(self):
        """Duplicate addresses keep the first-seen input section entry."""
        self.assertEqual(
            self._resolver(LLD_MAP_FIRST_WINS).resolve(0x1000)[1],
            'first.o')

    def test_empty_returns_empty_list(self):
        """Header-only map file returns empty list."""
        self.assertEqual(self.parser.parse(LLD_MAP_EMPTY), [])

    def test_section_offset_suffix_tolerated(self):
        """Sections with '+0xNN' offset suffixes are parsed correctly."""
        # 0x300000 has ":(.text.helper+0x4)" suffix; bare .o, not archive.
        self.assertEqual(
            self._resolver(LLD_MAP_BASIC).resolve(0x300000),
            ('', 'build/util.o'))

    def test_nonstandard_separator_spacing(self):
        """Input rows are classified by ':(' delimiter, not separator width."""
        resolver = self._resolver(LLD_MAP_NONSTANDARD_SPACING)
        self.assertEqual(resolver.resolve(0x1000), ('', 'odd_spacing.o'))
        self.assertEqual(resolver.resolve(0x2000), ('', 'wider_spacing.o'))


class TestLLDDetectMapFormat(unittest.TestCase):
    """Unit tests for LLD auto-detection."""

    def test_detect_lld(self):
        """LLD format detected by unique column header."""
        self.assertEqual(_detect_map_format(LLD_MAP_BASIC), 'lld')

    def test_gnu_ld_not_false_positive(self):
        """GNU LD content must not be misdetected as LLD."""
        self.assertEqual(_detect_map_format(MAP_WITH_ARCHIVES), 'gnu_ld')

    def test_iar_not_false_positive(self):
        """IAR detection takes precedence over LLD fallthrough."""
        self.assertEqual(_detect_map_format(IAR_MAP_BASIC), 'iar')

    def test_from_file_auto_detects_lld(self):
        """Auto-detect LLD format when loading from file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            map_path = Path(tmpdir) / 'test.map'
            map_path.write_text(LLD_MAP_BASIC, encoding='utf-8')
            resolver = MapFileResolver.from_file(str(map_path))
        self.assertEqual(
            resolver.resolve(0x1180ec),
            ('/home/user/.rustup/lib/libcompiler_builtins.rlib',
             'compiler_builtins.rcgu.o')
        )


if __name__ == '__main__':
    unittest.main()
