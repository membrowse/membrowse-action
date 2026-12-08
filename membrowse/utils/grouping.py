"""Split a memory region's used bytes by library or by source file."""

import posixpath
from collections import Counter, defaultdict
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..analysis.paths import case_insensitive, to_posix

GROUP_BY_LIBRARY = 'library'
GROUP_BY_FILE = 'file'
GROUP_BY_CHOICES = (GROUP_BY_LIBRARY, GROUP_BY_FILE)

UNKNOWN = '(unknown)'
LTO = '(LTO)'


def default_group_by(symbols: List[Dict[str, Any]]) -> str:
    """Library when a map file supplied archives or objects, else source file."""
    if any(s.get('archive') or s.get('object_file') for s in symbols):
        return GROUP_BY_LIBRARY
    return GROUP_BY_FILE


def _group_key(symbol: Dict[str, Any], group_by: str) -> str:
    if group_by == GROUP_BY_FILE:
        return symbol.get('source_file') or UNKNOWN
    # An object linked directly, not from an archive, is its own group
    return symbol.get('archive') or symbol.get('object_file') or UNKNOWN


def base_name(path: str) -> str:
    """Last component of a path with either kind of separator."""
    return posixpath.basename(to_posix(path)) or path


def distinct_names(paths: Iterable[str]) -> Dict[str, str]:
    """Map each path to its base name, with as many parent directories as it
    takes to tell it from the others: uart/init.c and spi/init.c."""
    names = {}
    pending = {path: to_posix(path).split('/') for path in paths}
    depth = 1
    while pending:
        tails = {path: '/'.join(parts[-depth:]) for path, parts in pending.items()}
        uses = Counter(tails.values())
        for path, tail in tails.items():
            # A path that has no more directories is shown whole
            if uses[tail] == 1 or depth >= len(pending[path]):
                names[path] = tail
                del pending[path]
        depth += 1
    return names


def _path_key(path: str) -> str:
    """Windows paths of one file can differ in case."""
    return path.lower() if case_insensitive(path) else path


def with_distinct_source_files(report: Dict[str, Any]) -> Dict[str, Any]:
    """Return the report with a different source_file for each source_path.

    Reports name most files by base name only. Files that share a name get
    the directories that tell them apart; other names stay as they are.
    """
    paths_by_name: Dict[str, Dict[str, str]] = defaultdict(dict)
    for symbol in report.get('symbols', []):
        if symbol.get('source_path'):
            path = symbol['source_path']
            paths_by_name[symbol['source_file']].setdefault(_path_key(path), path)

    names = {}
    for paths in paths_by_name.values():
        if len(paths) > 1:
            distinct = distinct_names(paths.values())
            names.update({key: distinct[path] for key, path in paths.items()})
    if not names:
        return report
    return {**report, 'symbols': [
        {**s, 'source_file': names.get(_path_key(s.get('source_path') or ''),
                                       s.get('source_file', ''))}
        for s in report['symbols']]}


def without_source_paths(report: Dict[str, Any]) -> Dict[str, Any]:
    """Return the report as it is uploaded, without the symbols' source_path."""
    if not any('source_path' in s for s in report.get('symbols', [])):
        return report
    return {**report, 'symbols': [
        {key: value for key, value in s.items() if key != 'source_path'}
        for s in report['symbols']]}


def _tail_key(path: str, depth: int) -> str:
    return '/'.join(_path_key(to_posix(path)).split('/')[-depth:])


def _shared_names(old: Iterable[str], new: Iterable[str]) -> Dict[str, str]:
    """Name the paths of two reports so that one file has one name in both.

    Builds in different directories record different paths, so a path is
    named by its base name. Where a report has several of a name, both use as
    many parent directories as it takes to tell them apart.
    """
    sides: Dict[str, Tuple[set, set]] = defaultdict(lambda: (set(), set()))
    for side, paths in enumerate((old, new)):
        for path in paths:
            sides[_tail_key(path, 1)][side].add(path)

    names, shown = {}, {}
    for paths in sides.values():
        depth = 1
        while any(len({_tail_key(p, depth) for p in side}) < len({_path_key(p) for p in side})
                  for side in paths):
            depth += 1
        for path in sorted(paths[1]) + sorted(paths[0]):
            tail = '/'.join(to_posix(path).split('/')[-depth:])
            names[path] = shown.setdefault(_tail_key(path, depth), tail)
    return names


def is_lto_object(path: str) -> bool:
    """Whether path is a temporary object of GCC's link-time optimization."""
    return path.endswith('.ltrans.o')


def shared_source_names(old: List[Dict[str, Any]],
                        new: List[Dict[str, Any]]) -> Dict[str, str]:
    """Map source_path to a name that matches up between two reports.

    Has only the files whose source_file stands for several files. A report
    without source_path cannot tell them apart, so they then stay one name.
    """
    paths: Dict[str, Tuple[set, set]] = defaultdict(lambda: (set(), set()))
    without_path = set()
    for side, symbols in enumerate((old, new)):
        for symbol in symbols:
            if symbol.get('source_path'):
                paths[symbol['source_file']][side].add(symbol['source_path'])
            else:
                without_path.add(symbol.get('source_file'))
    names = {}
    for source_file, sides in paths.items():
        if source_file not in without_path and any(
                len({_path_key(p) for p in side}) > 1 for side in sides):
            names.update(_shared_names(*sides))
    return names


def name_libraries(old: List[Dict[str, Any]], new: List[Dict[str, Any]]) -> None:
    """Set archive of two reports' symbols to library names that match up.

    Objects that were linked directly count as libraries.
    """
    def library(symbol: Dict[str, Any]) -> str:
        return symbol.get('archive') or symbol.get('object_file') or ''

    names = _shared_names(*({library(s) for s in symbols if library(s)}
                            for symbols in (old, new)))
    for symbol in old + new:
        path = library(symbol)
        # Their names are random and the code in them varies
        symbol['archive'] = LTO if is_lto_object(path) else names.get(path, '')


class RegionGrouper:  # pylint: disable=too-few-public-methods
    """Attributes the bytes of each section to groups of symbols."""

    def __init__(self, report: Dict[str, Any], group_by: Optional[str] = None):
        symbols = report.get('symbols', [])
        self.group_by = group_by or default_group_by(symbols)
        # Bit 0 of an Arm function's address is the Thumb flag
        self._thumb = report.get('machine') == 'EM_ARM'
        self._sections: Dict[str, Counter] = {}

        by_section = defaultdict(list)
        for symbol in symbols:
            # A thread-local symbol's address is an offset, not a location
            if symbol.get('size', 0) > 0 and symbol.get('type') != 'TLS':
                by_section[symbol.get('section')].append(symbol)
        for name, section_symbols in by_section.items():
            self._sections[name] = self._section_groups(section_symbols)

    def _start(self, symbol: Dict[str, Any]) -> int:
        address = symbol.get('address', 0)
        if self._thumb and symbol.get('type') == 'FUNC':
            return address & ~1
        return address

    def _section_groups(self, symbols: List[Dict[str, Any]]) -> Counter:
        """Bytes per group; bytes that several symbols cover count once."""
        groups: Counter = Counter()
        covered_to = 0
        for symbol in sorted(symbols, key=lambda s: (self._start(s), -s['size'])):
            start = max(self._start(symbol), covered_to)
            end = self._start(symbol) + symbol['size']
            if end > start:
                groups[_group_key(symbol, self.group_by)] += end - start
                covered_to = end
        return groups

    def region_totals(self, region: Dict[str, Any]) -> Counter:
        """Bytes per group in a region, without the bytes no symbol covers.

        Sections are matched by name: initialized data is listed in the
        region it runs from and in the one that stores its initial values,
        under different addresses.
        """
        groups: Counter = Counter()
        names = {s.get('name') for s in region.get('sections', []) if s.get('size', 0) > 0}
        for name in names:
            groups.update(self._sections.get(name, {}))
        return groups

    def region_groups(self, region: Dict[str, Any]) -> Dict[str, int]:
        """region_totals() with libraries named for display."""
        groups = self.region_totals(region)
        if self.group_by == GROUP_BY_FILE:
            return dict(groups)
        names = distinct_names(groups)
        return {names[key]: size for key, size in groups.items()}
