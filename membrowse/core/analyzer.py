#!/usr/bin/env python3
# pylint: disable=duplicate-code
"""
ELF file analysis and data extraction.

This module provides the main ELFAnalyzer class that coordinates the analysis
of ELF files using specialized component classes for symbols, sections, and DWARF data.
"""

import logging
import os
from pathlib import Path
from typing import Dict, List, Any, Optional
from elftools.elf.elffile import ELFFile
from elftools.common.exceptions import ELFError

from .models import ELFMetadata, Symbol, MemorySection
from .exceptions import ELFAnalysisError
from ..analysis.dwarf import DWARFProcessor
from ..analysis.sources import SourceFileResolver
from ..analysis.symbols import SymbolExtractor
from ..analysis.symtab import symtab_symbols
from ..analysis.sections import SectionAnalyzer
from ..analysis.mapfile import MapFileResolver, OutputSectionFilter
from ..analysis.alignment import detect_alignment_padding
from ..analysis.relocatable import is_relocatable, lay_out_sections
from ..linker.elf_info import ELFParser, Architecture

logger = logging.getLogger(__name__)


class ELFAnalyzer:  # pylint: disable=too-many-instance-attributes
    """Low-level ELF file analysis and data extraction.

    Use this class for direct access to ELF file contents including symbols,
    sections, metadata, and program headers. For most use cases, prefer
    :class:`ReportGenerator` which provides a higher-level interface.

    Example::

        import membrowse

        analyzer = membrowse.ELFAnalyzer("firmware.elf")

        # Get ELF metadata
        meta = analyzer.get_metadata()
        print(f"Architecture: {meta.architecture}")
        print(f"Machine: {meta.machine}")
        print(f"Entry point: 0x{meta.entry_point:08x}")

        # Get all symbols
        symbols = analyzer.get_symbols()
        print(f"Total symbols: {len(symbols)}")

        # Find largest functions
        functions = [s for s in symbols if s.type == 'STT_FUNC']
        largest = sorted(functions, key=lambda s: s.size, reverse=True)[:10]
        for sym in largest:
            print(f"{sym.name}: {sym.size} bytes ({sym.source_file})")

        # Get sections
        section_totals, sections = analyzer.get_sections()
        for section in sections:
            print(f"{section.name}: {section.size} bytes at 0x{section.address:08x}")

    Note:
        The analyzer opens the ELF file on initialization and keeps it open
        for the lifetime of the object. The file is closed when the analyzer
        is garbage collected.

    Attributes:
        elf_path: Path to the ELF file.
        elffile: The underlying pyelftools ELFFile object.
    """

    def __init__(self, elf_path: str,  # pylint: disable=too-many-arguments
                 skip_line_program: bool = False,
                 map_file_path: Optional[str] = None,
                 source_root: Optional[str] = None,
                 *, exclude_alignment: bool = False):
        """Initialize ELF analyzer with file path and component setup.

        Args:
            elf_path: Path to the ELF file to analyze.
            skip_line_program: Skip DWARF line program processing for faster
                analysis. This improves speed by ~24-31% but reduces source
                file mapping coverage from ~97% to ~88% (ARM) or ~76% to ~65% (ESP32).
            map_file_path: Optional path to a linker map file (GNU LD, LLD
                or IAR) for archive/object file attribution on symbols.
            source_root: Directory that symbols' source files are reported
                relative to (e.g. the repository checkout). Files outside it,
                or every file when None, are reported by basename.
            exclude_alignment: Also read the ALIGN padding from the map
                file, for :meth:`get_alignment_padding`.

        Raises:
            ELFAnalysisError: If the file doesn't exist or cannot be read.
        """
        self.elf_path = Path(elf_path)
        self.skip_line_program = skip_line_program
        self.map_file_path = map_file_path
        self._validate_elf_file()

        # Open ELF file once and reuse throughout
        # pylint: disable=consider-using-with
        self._elf_file_handle = open(self.elf_path, 'rb')
        try:
            self.elffile = ELFFile(self._elf_file_handle)
            relocatable = is_relocatable(self.elffile)
            if relocatable:
                self.elffile = ELFFile(lay_out_sections(self.elffile))

            # Cache for expensive string operations and file paths
            self._system_header_cache = {}

            # Get symbol addresses we need to map
            symbol_addresses = self._get_symbol_addresses_to_map(self.elffile)

            # Detect architecture for address tolerance
            machine = self.elffile.header['e_machine']

            # Process DWARF information
            dwarf_processor = DWARFProcessor(
                self.elffile,
                symbol_addresses,
                skip_line_program=skip_line_program,
                machine=machine
            )
            self._dwarf_data = dwarf_processor.process_dwarf_info()

            # Initialize specialized analyzers
            self._source_resolver = SourceFileResolver(
                self._dwarf_data, self._system_header_cache, source_root=source_root)
            self._symbol_extractor = SymbolExtractor(self.elffile)
            self._section_analyzer = SectionAnalyzer(self.elffile)

            # Initialize map file resolver (optional)
            if map_file_path:
                # Non-ALLOC sections list input sections at file offsets,
                # which collide with real addresses in the map
                self._map_resolver = MapFileResolver.from_file(
                    map_file_path,
                    OutputSectionFilter(
                        self._section_analyzer.section_alloc_flags()),
                    alignment=exclude_alignment)
                if relocatable:
                    # Its addresses are not those of the sections laid out here
                    logger.warning(
                        "%s is a relocatable file: symbols are not matched to "
                        "object files, as map file %s has no addresses for them",
                        self.elf_path, map_file_path)
                    padding = self._map_resolver.alignment_padding
                    self._map_resolver = MapFileResolver.null()
                    self._map_resolver.alignment_padding = padding
            else:
                self._map_resolver = MapFileResolver.null()
        except Exception:
            self._elf_file_handle.close()
            raise

    def _validate_elf_file(self) -> None:
        """Validate that the ELF file exists and is readable."""
        if not self.elf_path.exists():
            raise ELFAnalysisError(f"ELF file not found: {self.elf_path}")

        if not os.access(self.elf_path, os.R_OK):
            raise ELFAnalysisError(f"Cannot read ELF file: {self.elf_path}")

    def __del__(self):
        """Clean up file handle."""
        if hasattr(self, '_elf_file_handle'):
            self._elf_file_handle.close()

    def _get_symbol_addresses_to_map(self, elffile) -> set:
        """Get set of symbol addresses that we actually need to map."""
        symbol_addresses = set()

        for symbol in symtab_symbols(elffile) or ():
            if self._is_valid_symbol(symbol):
                symbol_addresses.add(symbol['st_value'])

        return symbol_addresses

    def _is_valid_symbol(self, symbol) -> bool:
        """Check if symbol should be included in analysis."""
        if not symbol.name or symbol.name.startswith('$'):
            return False

        symbol_type = symbol['st_info']['type']
        symbol_binding = symbol['st_info']['bind']

        # Skip local symbols unless they're significant
        if (symbol_binding == 'STB_LOCAL' and
            symbol_type not in ['STT_FUNC', 'STT_OBJECT'] and
                symbol['st_size'] == 0):
            return False

        return True

    def get_metadata(self) -> ELFMetadata:
        """Extract ELF file metadata.

        Returns:
            ELFMetadata dataclass with fields:

            - ``architecture``: ISA string (e.g. "ARM", "Xtensa", "RISC-V"),
              or None if the ELF machine type is unrecognized.
            - ``file_type``: e.g., "ET_EXEC", "ET_DYN", "ET_REL"
            - ``machine``: e.g., "EM_ARM", "EM_XTENSA", "EM_RISCV"
            - ``entry_point``: Entry point address (int)
            - ``bit_width``: 32 or 64
            - ``endianness``: "little" or "big"
            - ``toolchain``: Compiler and version (e.g. "gcc-12.2.0",
              "clang-15.0.0"), or None if not detectable.
        """
        header = self.elffile.header

        arch = ELFParser.MACHINE_TYPES.get(
            header['e_machine'], Architecture.UNKNOWN)
        isa = arch.value if arch is not Architecture.UNKNOWN else None

        return ELFMetadata(
            architecture=isa,
            file_type=header['e_type'],
            machine=header['e_machine'],
            entry_point=header['e_entry'],
            bit_width=self.elffile.elfclass,
            endianness='little' if self.elffile.little_endian else 'big',
            toolchain=self._section_analyzer.detect_toolchain(),
        )

    def get_sections(self) -> List[MemorySection]:
        """Extract ELF section information.

        Returns:
            List of MemorySection objects with fields:
            name, address, size, type, end_address.
        """
        return self._section_analyzer.analyze_sections()

    def get_alignment_padding(self) -> Dict[str, int]:
        """Return section name -> bytes of explicit ``ALIGN`` padding.

        Exact from a GNU LD or LLD map file, none for IAR, estimated from
        the ELF symbols (with a warning) otherwise. The map file's padding
        is read when the analyzer is created with ``exclude_alignment``.
        See :mod:`membrowse.analysis.alignment`.
        """
        return detect_alignment_padding(
            self.elffile, self._map_resolver.alignment_padding,
            self._section_analyzer.detect_toolchain(),
            map_given=bool(self.map_file_path))

    def get_all_section_names(self) -> set:
        """Return names of every section in the ELF, including non-ALLOC
        sections (e.g. ``.debug_info``, ``.comment``).

        Unlike :meth:`get_sections`, this is not restricted to ``SHF_ALLOC``
        sections — callers validating a user-supplied section name
        (e.g. ``--skip-section``) should use this so non-loaded sections
        aren't mistaken for missing.
        """
        return set(self._section_analyzer.section_alloc_flags())

    def get_symbols(self) -> List[Symbol]:
        """Extract symbols from the ELF file.

        Returns:
            List of Symbol dataclass objects with fields:

            - ``name``: Symbol name (demangled for C++).
            - ``address``: Symbol address.
            - ``size``: Symbol size in bytes.
            - ``type``: Symbol type, e.g., "STT_FUNC", "STT_OBJECT", "STT_NOTYPE".
            - ``binding``: Symbol binding, e.g., "STB_GLOBAL", "STB_LOCAL".
            - ``section``: Section name, e.g., ".text", ".data", ".bss".
            - ``source_file``: Source file path (if DWARF info available).
        """
        symbols = self._symbol_extractor.extract_symbols(
            self._source_resolver, self._map_resolver)
        self._source_resolver.log_source_root_coverage()
        return symbols

    def get_program_headers(self) -> List[Dict[str, Any]]:
        """Extract program headers."""
        segments = []

        try:
            for segment in self.elffile.iter_segments():
                segments.append({
                    'type': segment['p_type'],
                    'offset': segment['p_offset'],
                    'virt_addr': segment['p_vaddr'],
                    'phys_addr': segment['p_paddr'],
                    'file_size': segment['p_filesz'],
                    'mem_size': segment['p_memsz'],
                    'flags': self._decode_segment_flags(segment['p_flags']),
                    'align': segment['p_align']
                })

        except (IOError, OSError) as e:
            raise ELFAnalysisError(
                f"Failed to read ELF file for program headers: {e}") from e
        except ELFError as e:
            raise ELFAnalysisError(
                f"Invalid ELF file format during program header extraction: {e}") from e

        return segments

    def _decode_segment_flags(self, flags: int) -> str:
        """Decode segment flags to readable string."""
        flag_str = ""
        if flags & 0x4:  # PF_R
            flag_str += "R"
        if flags & 0x2:  # PF_W
            flag_str += "W"
        if flags & 0x1:  # PF_X
            flag_str += "X"
        return flag_str or "---"
