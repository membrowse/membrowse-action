"""Split a memory region's used bytes by library or by source file."""

import posixpath
from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional

GROUP_BY_LIBRARY = 'library'
GROUP_BY_FILE = 'file'
GROUP_BY_CHOICES = (GROUP_BY_LIBRARY, GROUP_BY_FILE)

UNKNOWN = '(unknown)'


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
    return posixpath.basename(path.replace('\\', '/')) or path


def _shorten_paths(groups: Counter) -> Dict[str, int]:
    """Replace paths with base names where those are unique."""
    names = Counter(base_name(key) for key in groups)
    return {base_name(key) if names[base_name(key)] == 1 else key: size
            for key, size in groups.items()}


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

    def region_groups(self, region: Dict[str, Any]) -> Dict[str, int]:
        """Bytes per group in a region, without the bytes no symbol covers.

        Sections are matched by name: initialized data is listed in the
        region it runs from and in the one that stores its initial values,
        under different addresses.
        """
        groups: Counter = Counter()
        names = {s.get('name') for s in region.get('sections', []) if s.get('size', 0) > 0}
        for name in names:
            groups.update(self._sections.get(name, {}))
        return _shorten_paths(groups)
