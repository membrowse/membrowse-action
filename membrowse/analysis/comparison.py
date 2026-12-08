"""Match the symbols of two reports and classify what changed.

This is the platform's algorithm (MemoryComparator in membrowse-core), so a
local comparison names the same changes as the one for a commit. Keep the two
in step.
"""

import json
import re
from collections import defaultdict, deque
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

Symbol = Dict[str, Any]

_RE_LANON = re.compile(r'(\.Lanon\.[0-9a-f]+)\.\d+')
_RE_RUST_V0_CRATE = re.compile(r'Cs[0-9a-zA-Z]+_')
_RE_RUST_LEGACY_DEMANGLED = re.compile(r'::h[0-9a-f]{16}(?:\.\d+)?$')
_RE_RUST_LEGACY_MANGLED = re.compile(r'17h[0-9a-f]{16}E')
_RE_NUMERIC_SUFFIX = re.compile(r'\.\d+$')

# The first pattern that matches a name decides what it is normalized to
_VOLATILE_NAME_PARTS = (
    (_RE_LANON, r'\1.*'),                 # anonymous constant: volatile index
    (_RE_RUST_V0_CRATE, 'Cs*_'),          # Rust v0 crate disambiguator
    (_RE_RUST_LEGACY_DEMANGLED, '::h*'),  # legacy Rust hash, demangled
    (_RE_RUST_LEGACY_MANGLED, '17h*E'),   # legacy Rust hash, mangled
    (_RE_NUMERIC_SUFFIX, '.*'),           # .199, numbered by the compiler
)

# How the platform names the missing section of a symbol; affects sorting
_NO_SECTION = '__ORPHAN_SECTION__'

_LOCATION_FIELDS = ('address', 'source_file', 'archive', 'object_file')
_COMPARED_FIELDS = ('size', 'section', 'type', 'binding') + _LOCATION_FIELDS


class SymbolChanges(NamedTuple):
    """Symbols that differ between two reports.

    Modified and moved symbols are the new ones, with the previous values of
    the changed fields under ``old``. A symbol that went to another section
    is in both removed and added.
    """
    added: List[Symbol]
    removed: List[Symbol]
    modified: List[Symbol]
    moved: List[Symbol]


def _prepare_symbols(symbols: List[Symbol]) -> List[Symbol]:
    """Copy symbols with one form for missing values, without duplicates."""
    unique = {}
    for symbol in symbols:
        key = (symbol.get('name'), symbol.get('address'), symbol.get('size'))
        if key in unique:
            continue
        prepared = dict(symbol)
        for field in ('section', 'source_file', 'archive', 'object_file', 'type', 'binding'):
            value = prepared.get(field)
            prepared[field] = '' if value is None or value == 'None' else value
        unique[key] = prepared
    return list(unique.values())


def _identity(symbol: Symbol) -> tuple:
    return tuple(symbol.get(field) for field in _COMPARED_FIELDS)


def _by_address(symbol: Symbol) -> tuple:
    return (symbol.get('address') or 0, symbol.get('size') or 0)


def _by_section_and_size(symbol: Symbol) -> tuple:
    return (symbol['section'] or _NO_SECTION, symbol.get('size') or 0, symbol.get('address') or 0)


def _unmatched(old: List[Symbol], new: List[Symbol]) -> Tuple[List[Symbol], List[Symbol]]:
    """Drop the symbols that are the same in both lists, pair by pair."""
    old_by_identity = defaultdict(list)
    for symbol in old:
        old_by_identity[_identity(symbol)].append(symbol)
    new_left = []
    for symbol in new:
        same = old_by_identity.get(_identity(symbol))
        if same:
            same.pop(0)
        else:
            new_left.append(symbol)
    return [s for symbols in old_by_identity.values() for s in symbols], new_left


def _order_for_pairing(old: List[Symbol],
                       new: List[Symbol]) -> Tuple[List[Symbol], List[Symbol]]:
    """Reorder two sorted lists so that symbols of the same source file pair up.

    Static symbols of different files can share a name. Symbols without a
    counterpart in their file follow in their original order, so one that
    went to another file is still paired.
    """
    new_by_file = defaultdict(deque)
    for symbol in new:
        new_by_file[symbol['source_file']].append(symbol)
    paired_old, paired_new, old_left = [], [], []
    for symbol in old:
        same_file = new_by_file.get(symbol['source_file'])
        if same_file:
            paired_old.append(symbol)
            paired_new.append(same_file.popleft())
        else:
            old_left.append(symbol)
    paired_ids = {id(s) for s in paired_new}
    return paired_old + old_left, paired_new + [s for s in new if id(s) not in paired_ids]


def _with_old(new: Symbol, old: Symbol, fields: List[str]) -> Symbol:
    return {**new, 'old': {field: old.get(field) for field in fields}}


def _classify_pair(old: Symbol, new: Symbol, changes: SymbolChanges) -> bool:
    """Record how a pair differs. False when it is no pair: the section differs."""
    changed = [f for f in _COMPARED_FIELDS if old.get(f) != new.get(f)]
    if 'section' in changed:
        return False
    if not changed:
        return True
    if set(changed) <= set(_LOCATION_FIELDS):
        changes.moved.append(_with_old(new, old, changed))
        return True
    # A symbol that had no size and got another type or binding (a weak
    # alias, for example) did not grow
    if not old.get('size') and ('type' in changed or 'binding' in changed):
        changed = [f for f in changed if f != 'size']
    changes.modified.append(_with_old(new, old, changed))
    return True


def normalize_volatile_name(name: str) -> Optional[str]:
    """The name without the parts that differ between builds of the same
    code, None when it has none."""
    if name.startswith('{') and name.endswith('}'):
        # defmt log strings are symbols named with a JSON object
        try:
            fields = json.loads(name)
        except json.JSONDecodeError:
            fields = {}
        if 'data' in fields and 'disambiguator' in fields and 'tag' in fields:
            return f"defmt:{fields['tag']}:{fields['data']}"
    for pattern, replacement in _VOLATILE_NAME_PARTS:
        normalized = pattern.sub(replacement, name)
        if normalized != name:
            return normalized
    return None


def _group_by_volatile_name(symbols: List[Symbol]) -> Dict[str, List[Symbol]]:
    groups = defaultdict(list)
    for symbol in symbols:
        name = normalize_volatile_name(symbol['name'])
        if name is not None:
            groups[name].append(symbol)
    return groups


def _rematch_volatile_names(changes: SymbolChanges) -> None:
    """Pair added with removed symbols whose names differ in volatile parts."""
    added = _group_by_volatile_name(changes.added)
    removed = _group_by_volatile_name(changes.removed)
    still_added, still_removed = set(), set()
    for name in sorted(added.keys() & removed.keys()):
        old_left, new_left = _unmatched(removed[name], added[name])
        old_left.sort(key=_by_section_and_size)
        new_left.sort(key=_by_section_and_size)
        old_left, new_left = _order_for_pairing(old_left, new_left)
        pairs = min(len(old_left), len(new_left))
        unpaired = [(old, new) for old, new in zip(old_left, new_left)
                    if not _classify_pair(old, new, changes)]
        still_removed.update(id(s) for s in old_left[pairs:] + [p[0] for p in unpaired])
        still_added.update(id(s) for s in new_left[pairs:] + [p[1] for p in unpaired])

    def keep(symbol: Symbol, other: Dict[str, List[Symbol]], still: set) -> bool:
        return (normalize_volatile_name(symbol['name']) not in other
                or id(symbol) in still)

    changes.added[:] = [s for s in changes.added if keep(s, removed, still_added)]
    changes.removed[:] = [s for s in changes.removed if keep(s, added, still_removed)]


def compare_symbols(old_symbols: List[Symbol], new_symbols: List[Symbol]) -> SymbolChanges:
    """Compare the symbols of two reports.

    Symbols are matched by name. Of several with one name, those that did not
    change are matched first, then those in the same source file, and the
    rest in order of address.
    """
    old_by_name, new_by_name = defaultdict(list), defaultdict(list)
    for symbol in _prepare_symbols(old_symbols):
        old_by_name[symbol['name']].append(symbol)
    for symbol in _prepare_symbols(new_symbols):
        new_by_name[symbol['name']].append(symbol)

    changes = SymbolChanges([], [], [], [])
    for name in sorted(old_by_name.keys() | new_by_name.keys()):
        old_left, new_left = _unmatched(old_by_name.get(name, []), new_by_name.get(name, []))
        old_left.sort(key=_by_address)
        new_left.sort(key=_by_address)
        old_left, new_left = _order_for_pairing(old_left, new_left)
        for old, new in zip(old_left, new_left):
            if not _classify_pair(old, new, changes):
                changes.removed.append(old)
                changes.added.append(new)
        pairs = min(len(old_left), len(new_left))
        changes.removed.extend(old_left[pairs:])
        changes.added.extend(new_left[pairs:])

    _rematch_volatile_names(changes)
    return changes
