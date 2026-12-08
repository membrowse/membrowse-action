#!/usr/bin/env python3
"""
Memory report generation and coordination.

This module provides the main MemoryReportGenerator class that coordinates
the generation of comprehensive memory reports from ELF files and memory regions.
"""

import time
import logging
from typing import Dict, Any, List, Optional
from .models import MemoryRegion, MemoryReport
from .analyzer import ELFAnalyzer
from ..analysis.mapper import MemoryMapper
from ..analysis.alignment import exclude_padding
from ..analysis.esp_partition import (
    EspPartitionError, Partition, apply_app_partition)
from .exceptions import ELFAnalysisError

# Set up logger
logger = logging.getLogger(__name__)


class ReportGenerator:  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """Main class for generating comprehensive memory reports.

    This is the primary entry point for generating memory footprint reports
    from ELF files. It coordinates ELF analysis, linker script parsing,
    and report generation.

    Example::

        import membrowse

        # Parse linker scripts first
        regions = membrowse.parse_linker_scripts(["linker.ld"])

        # Generate report
        generator = membrowse.ReportGenerator(
            elf_path="firmware.elf",
            memory_regions_data=regions
        )
        report = generator.generate_report()

        # Access results
        print(f"Architecture: {report['architecture']}")
        print(f"Symbols: {len(report['symbols'])}")
        for name, region in report['memory_layout'].items():
            print(f"{name}: {region['utilization_percent']:.1f}% used")

    Attributes:
        elf_path: Path to the ELF file being analyzed.
        elf_analyzer: The underlying ELFAnalyzer instance.
    """

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
                 self,
                 elf_path: str,
                 memory_regions_data: Dict[str,
                                           Dict[str,
                                                Any]] = None,
                 skip_line_program: bool = False,
                 map_file_path: Optional[str] = None,
                 real_limits: Optional[Dict[str, int]] = None,
                 skip_sections: Optional[List[str]] = None,
                 source_root: Optional[str] = None,
                 exclude_alignment: bool = False,
                 app_partition: Optional[Partition] = None,
                 with_source_paths: bool = False):
        """Initialize the report generator.

        Args:
            elf_path: Path to the ELF file to analyze.
            memory_regions_data: Dictionary of memory region definitions from
                :func:`membrowse.parse_linker_scripts`. If not provided, the report
                will not include memory layout utilization data.
            skip_line_program: Skip DWARF line program processing for faster
                analysis at the cost of reduced source file coverage (~24-31% faster).
            map_file_path: Optional path to a linker map file (GNU LD, LLD
                or IAR) for archive/object file attribution on symbols.
            real_limits: Optional mapping of region name to the real
                ``limit_size`` used as the denominator for utilization. The
                ranges in ``memory_regions_data`` are used for section
                attribution (they may be inflated to capture overflow
                sections), and these values replace each region's
                ``limit_size`` before utilization is computed.
            skip_sections: Optional list of exact ELF section names (e.g.
                ``.debug_info``) to exclude from the report. Listed sections
                are removed before mapping, so they do not contribute to any
                region's ``used_size``; symbols residing in those sections
                are also dropped to keep the report consistent.
            source_root: Directory that symbols' source files are reported
                relative to; files outside it, or every file when None, are
                reported by basename.
            exclude_alignment: Take the padding of explicit ``. = ALIGN(n)``
                statements off each section's size before utilization is
                computed. Read from the map file when ``map_file_path`` is a
                GNU LD or LLD map (none for IAR), estimated from ELF symbols
                otherwise. Only padding at the end of a section is taken.
            app_partition: ESP-IDF app slot (from the build's partition
                table) to measure flash against. The flash window regions of
                the ESP-IDF linker scripts are replaced by one
                ``app_partition`` region holding the app image as esptool
                lays it out. None keeps the window regions.
            with_source_paths: Add each symbol's ``source_path``, the whole
                path of its source file. For display only: it is not part of
                the report schema.
        """
        self.elf_analyzer = ELFAnalyzer(
            elf_path, skip_line_program=skip_line_program,
            map_file_path=map_file_path, source_root=source_root,
            exclude_alignment=exclude_alignment)
        self.memory_regions_data = memory_regions_data
        self.elf_path = elf_path
        self.skip_line_program = skip_line_program
        self.real_limits = real_limits or {}
        self.skip_sections = set(skip_sections) if skip_sections else set()
        self.exclude_alignment = exclude_alignment
        self.app_partition = app_partition
        self.with_source_paths = with_source_paths
        self._alignment_padding: Optional[Dict[str, int]] = None

    def generate_report(self) -> MemoryReport:  # pylint: disable=too-many-locals
        """Generate comprehensive memory report.

        Returns:
            MemoryReport TypedDict containing the complete memory analysis report with keys:

            - ``file_path`` (str): Path to the analyzed ELF file.
            - ``architecture`` (str): Target ISA, e.g., "ARM", "Xtensa",
              "RISC-V", or None if unrecognized.
            - ``toolchain`` (str): Compiler+version, e.g., "gcc-12.2.0",
              "clang-15.0.7", or None if undetectable.
            - ``machine`` (str): Target machine, e.g., "EM_ARM", "EM_XTENSA".
            - ``entry_point`` (int): Entry point address.
            - ``file_type`` (str): ELF file type, e.g., "ET_EXEC".
            - ``symbols`` (list): List of symbol dicts with keys: name, address,
              size, type, binding, section, source_file.
            - ``program_headers`` (list): ELF program headers/segments.
            - ``memory_layout`` (dict): Memory region utilization data (only if
              memory_regions_data was provided). Maps region names to dicts with:
              address, limit_size, used_size, free_size, utilization_percent, sections.

        Raises:
            ELFAnalysisError: If ELF analysis fails.

        Example::

            report = generator.generate_report()

            # Find largest functions
            functions = [s for s in report['symbols'] if s['type'] == 'STT_FUNC']
            largest = sorted(functions, key=lambda s: s['size'], reverse=True)[:5]

            # Check memory utilization
            if 'FLASH' in report['memory_layout']:
                flash = report['memory_layout']['FLASH']
                print(f"FLASH: {flash['utilization_percent']:.1f}% used")
        """
        report_start_time = time.time()
        try:
            # Extract ELF data
            metadata = self.elf_analyzer.get_metadata()
            symbols = self.elf_analyzer.get_symbols()
            sections = self.elf_analyzer.get_sections()
            program_headers = self.elf_analyzer.get_program_headers()

            # Skip user-requested sections (and their symbols) before mapping
            # so they don't contribute to any region's used_size.
            if self.skip_sections:
                sections, symbols = self._apply_section_skips(sections, symbols)
            if self.exclude_alignment:
                sections = self.apply_alignment_exclusion(sections)

            # Convert memory regions data to MemoryRegion objects (if provided)
            memory_regions = {}
            if self.memory_regions_data:
                memory_regions = self._convert_to_memory_regions(
                    self.memory_regions_data)

                # Map sections to regions based on addresses and calculate
                # utilization
                unmapped = MemoryMapper.map_sections_to_regions(
                    sections, memory_regions)

                # If sections couldn't be mapped, try inferring regions from
                # ELF LOAD segments (e.g. when linker script symbols are
                # unresolved)
                if unmapped:
                    inferred = MemoryMapper.infer_regions_from_segments(
                        program_headers, memory_regions)
                    if inferred:
                        memory_regions.update(inferred)
                        # Re-map the previously unmapped sections
                        still_unmapped = MemoryMapper.map_sections_to_regions(
                            unmapped, memory_regions)
                        if still_unmapped:
                            logger.warning(
                                "%d section(s) could not be mapped to any "
                                "memory region: %s",
                                len(still_unmapped),
                                ', '.join(s.name for s in still_unmapped))

                self._replace_flash_windows(memory_regions, sections)

                # Swap attribution limit_size for the real limit (from a
                # separate limits linker script) before computing utilization.
                # Attribution used the broader range to classify overflow
                # sections; utilization math uses the real capacity.
                for name, real_size in self.real_limits.items():
                    region = memory_regions.get(name)
                    if region is not None:
                        region.limit_size = real_size

                MemoryMapper.calculate_utilization(memory_regions)

            # Calculate performance statistics
            total_time = time.time() - report_start_time
            symbols_with_source = sum(1 for s in symbols if s.source_file)

            logger.debug("Performance Summary:")
            logger.debug("  Total time: %.2fs", total_time)
            logger.debug("  Symbols processed: %d", len(symbols))
            if symbols:
                logger.debug("  Avg time per symbol: %.2fms",
                            total_time / len(symbols) * 1000)
                logger.debug("  Source mapping success: %.1f%%",
                            symbols_with_source / len(symbols) * 100)
            else:
                logger.debug("  Avg time per symbol: 0ms")
                logger.debug("  Source mapping success: 0%%")

            # Build final report
            report = {
                'file_path': str(
                    self.elf_path),
                'architecture': metadata.architecture,
                'toolchain': metadata.toolchain,
                'entry_point': metadata.entry_point,
                'file_type': metadata.file_type,
                'machine': metadata.machine,
                'symbols': [
                    symbol.to_dict(self.with_source_paths) for symbol in symbols],
                'program_headers': program_headers,
                'memory_layout': {
                    name: region.to_dict() for name,
                    region in memory_regions.items()}}

            return report

        except EspPartitionError:
            raise
        except Exception as e:
            raise ELFAnalysisError(
                f"Failed to generate memory report: {e}") from e

    def _replace_flash_windows(self, memory_regions, sections) -> None:
        """With an ESP-IDF app partition, replace the flash window regions
        with the ``app_partition`` region (no-op otherwise)."""
        if self.app_partition is None:
            return
        apply_app_partition(
            memory_regions, self.elf_analyzer.elffile, sections,
            self.app_partition)

    def _apply_section_skips(self, sections, symbols):
        """Remove sections (and symbols inside them) whose names appear in
        ``self.skip_sections``. Names are matched exactly.

        ``present``/``missing`` are computed against every section in the
        ELF (including non-ALLOC sections like ``.debug_info``), not just
        the ALLOC ones returned by :meth:`ELFAnalyzer.get_sections`, so
        ``--skip-section .debug_info`` warns only when the section truly
        isn't there and still filters its symbols out of the report.
        """
        skip = self.skip_sections
        all_section_names = self.elf_analyzer.get_all_section_names()
        present = skip & all_section_names
        missing = skip - all_section_names

        if present:
            logger.info(
                "Skipping %d section(s) per --skip-section: %s",
                len(present), ", ".join(sorted(present)))
        if missing:
            logger.warning(
                "--skip-section name(s) not present in ELF: %s",
                ", ".join(sorted(missing)))

        kept_sections = [s for s in sections if s.name not in skip]
        kept_symbols = [s for s in symbols if s.section not in skip]
        return kept_sections, kept_symbols

    def apply_alignment_exclusion(self, sections):
        """Return ``sections`` with alignment padding taken off their sizes.

        The sections keep their addresses; only ``size`` and
        ``end_address`` shrink, so region utilization and PR diffs follow
        the real content.
        """
        first = self._alignment_padding is None
        if first:
            self._alignment_padding = self.elf_analyzer.get_alignment_padding()
        sections, excluded = exclude_padding(sections, self._alignment_padding)
        if not first:
            return sections
        if excluded:
            logger.info(
                "Excluding %d B of alignment padding: %s",
                sum(excluded.values()),
                ", ".join(f"{name} {size} B"
                          for name, size in sorted(excluded.items())))
        else:
            logger.info("No alignment padding found to exclude")
        return sections

    def _convert_to_memory_regions(
        self, regions_data: Dict[str, Dict[str, Any]]
    ) -> Dict[str, MemoryRegion]:
        """Convert parsed linker script data to MemoryRegion objects.

        Args:
            regions_data: Dictionary of memory region data from linker scripts

        Returns:
            Dictionary mapping region names to MemoryRegion objects
        """
        regions = {}
        for name, data in regions_data.items():
            regions[name] = MemoryRegion(
                address=data['address'],
                limit_size=data['limit_size'],
                # The linker parser gives the region's attributes ('rx',
                # 'xrw'); a region declared without them stays UNKNOWN.
                type=data.get('attributes') or data.get('type') or 'UNKNOWN'
            )
        return regions
