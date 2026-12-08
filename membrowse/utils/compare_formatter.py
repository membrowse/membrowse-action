"""Human-readable comparison of two memory reports."""

from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional, Tuple

from ..analysis.comparison import SymbolChanges, compare_symbols
from .formatter import region_used_sizes
from .grouping import (
    GROUP_BY_FILE, GROUP_BY_LIBRARY, RegionGrouper, base_name, default_group_by,
    distinct_names)

BAR_WIDTH = 40
TOP_GROUPS = 15
TOP_SYMBOLS = 20

Report = Dict[str, Any]


def _title(text: str) -> List[str]:
    return [text, "=" * len(text), ""]


def _percent(region: Optional[Dict[str, Any]], used: int) -> str:
    limit = (region or {}).get('limit_size', 0)
    return f"{used / limit * 100:.1f}%" if limit else "-"


def _change_bar(before: int, after: int, limit: int) -> str:
    """Usage bar with the change marked: + is newly used, - is freed.

    A bar like [████████++░░░░░░░░░░]. Any change gets at least one
    character, however small it is. Empty for a region without a size.
    """
    if not limit:
        return ""
    start, end = (min(BAR_WIDTH, size * BAR_WIDTH // limit) for size in sorted((before, after)))
    if before != after and start == end:
        start = min(start, BAR_WIDTH - 1)
        end = start + 1
    mark = '+' if after > before else '-'
    return f"[{'█' * start}{mark * (end - start)}{'░' * (BAR_WIDTH - end)}]"


def _format_regions(old: Report, new: Report) -> List[str]:
    """Used size of every region that changed."""
    old_layout, new_layout = old['memory_layout'], new['memory_layout']
    old_used, new_used = region_used_sizes(old_layout), region_used_sizes(new_layout)
    names = sorted({**old_layout, **new_layout}, key=lambda n: (
        new_layout.get(n) or old_layout[n]).get('address') or 0)
    header = (f"{'Region':<20} {'Old':>12}  {'New':>12}  {'Change':>12}  "
              f"{'Utilization (+ added, - freed)'}")
    lines = [header, "-" * (64 + BAR_WIDTH + 18)]
    for name in names:
        before, after = old_used.get(name, 0), new_used.get(name, 0)
        old_limit = old_layout.get(name, {}).get('limit_size')
        new_limit = new_layout.get(name, {}).get('limit_size')
        if before == after and old_limit == new_limit:
            continue
        note = ""
        if name not in old_layout:
            note = "  new region"
        elif name not in new_layout:
            note = "  removed region"
        elif old_limit != new_limit:
            note = f"  size {old_limit:,} -> {new_limit:,}"
        bar = _change_bar(before, after, new_limit or old_limit or 0)
        lines.append(
            f"{name:<20} {before:>12,}  {after:>12,}  {after - before:>+12,}  "
            f"{bar} {_percent(old_layout.get(name), before)} -> "
            f"{_percent(new_layout.get(name), after)}{note}")
    if len(lines) == 2:
        return ["No region changed in size.", ""]
    return lines + [""]


def _common_keys(old: Counter, new: Counter) -> Tuple[Counter, Counter]:
    """Rename groups so that one library has one key in both reports.

    Builds in different directories record different paths. A library is
    matched by base name when neither report has two of that name.
    """
    paths = defaultdict(lambda: (set(), set()))
    for side, groups in enumerate((old, new)):
        for key in groups:
            paths[base_name(key)][side].add(key)
    renamed = []
    for groups in (old, new):
        result: Counter = Counter()
        for key, size in groups.items():
            name = base_name(key)
            ambiguous = any(len(keys) > 1 for keys in paths[name])
            result[key if ambiguous else name] += size
        renamed.append(result)
    return renamed[0], renamed[1]


def _group_deltas(old: Tuple[RegionGrouper, Dict[str, Any]],
                  new: Tuple[RegionGrouper, Dict[str, Any]]) -> List[Tuple[str, int]]:
    """(group, change in bytes) of one region, largest change first."""
    old_groups, new_groups = (grouper.region_totals(region) for grouper, region in (old, new))
    if new[0].group_by == GROUP_BY_LIBRARY:
        old_groups, new_groups = _common_keys(old_groups, new_groups)
        names = distinct_names(old_groups.keys() | new_groups.keys())
    else:
        names = {key: key for key in old_groups.keys() | new_groups.keys()}
    deltas = [(names[key], new_groups[key] - old_groups[key]) for key in names]

    total = sum(sum(s.get('size', 0) for s in region.get('sections', [])) * sign
                for (_, region), sign in ((old, -1), (new, 1)))
    deltas.append(("(no symbol)", total - sum(delta for _, delta in deltas)))
    return sorted((d for d in deltas if d[1]), key=lambda d: (-abs(d[1]), d[0]))


def _format_groups(old: Report, new: Report, group_by: Optional[str],
                   show_all: bool) -> List[str]:
    """Change of each region per library or source file."""
    if group_by is None:
        # Library names are only comparable when both reports have them
        both = {default_group_by(r['symbols']) for r in (old, new)}
        group_by = GROUP_BY_LIBRARY if both == {GROUP_BY_LIBRARY} else GROUP_BY_FILE
    old_grouper, new_grouper = RegionGrouper(old, group_by), RegionGrouper(new, group_by)
    lines = []
    for name in sorted(old['memory_layout'].keys() | new['memory_layout'].keys()):
        rows = _group_deltas((old_grouper, old['memory_layout'].get(name, {})),
                             (new_grouper, new['memory_layout'].get(name, {})))
        if not rows:
            continue
        if not show_all and len(rows) > TOP_GROUPS + 1:
            rest = rows[TOP_GROUPS:]
            rows = rows[:TOP_GROUPS] + [(f"({len(rest)} more)", sum(d for _, d in rest))]
        lines += _title(f"{name} by {group_by}")
        for group, delta in rows:
            if len(group) > 58:
                group = "..." + group[-55:]
            lines.append(f"{group:<60} {delta:>+12,}")
        lines.append("")
    return lines


def _symbol_rows(changes: SymbolChanges) -> List[Tuple[int, int, str, Dict[str, Any]]]:
    """(old size, new size, kind, symbol) of symbols that changed in size."""
    rows = [(0, s.get('size') or 0, 'added', s) for s in changes.added]
    rows += [(s.get('size') or 0, 0, 'removed', s) for s in changes.removed]
    rows += [(s['old']['size'] or 0, s.get('size') or 0, 'changed', s)
             for s in changes.modified if 'size' in s['old']]
    rows = [row for row in rows if row[0] != row[1]]
    return sorted(rows, key=lambda r: (-abs(r[1] - r[0]), r[3]['name'], r[2]))


def _format_symbols(changes: SymbolChanges, show_all: bool) -> List[str]:
    """Symbols that were added, removed or changed in size."""
    rows = _symbol_rows(changes)
    if not rows:
        return ["No symbol changed in size.", ""]
    counts = Counter(kind for _, _, kind, _ in rows)
    shown = rows if show_all else rows[:TOP_SYMBOLS]
    lines = _title("Symbols" if len(shown) == len(rows)
                   else f"Top {TOP_SYMBOLS} Symbol Changes")
    header = (f"{'Name':<40} {'Change':>10}  {'Old':>10}  {'New':>10}  {'':<8} "
              f"{'Section':<20} {'Source':<30}")
    lines += [header, "-" * len(header)]
    for before, after, kind, symbol in shown:
        name, section, source = symbol['name'], symbol['section'], symbol['source_file']
        name = name[:35] + "..." if len(name) > 38 else name
        section = section[:15] + "..." if len(section) > 18 else section
        source = "..." + source[-25:] if len(source) > 28 else source
        lines.append(
            f"{name:<40} {after - before:>+10,}  {before:>10,}  {after:>10,}  {kind:<8} "
            f"{section:<20} {source}".rstrip())
    lines += ["", f"{counts['added']} added, {counts['removed']} removed, "
                  f"{counts['changed']} changed in size", ""]
    return lines


def format_comparison(old: Report, new: Report, group_by: Optional[str] = None,
                      show_all: bool = False) -> str:
    """Format what changed from one report to another.

    Args:
        old: Report to compare with
        new: Report of the newer build
        group_by: 'library' or 'file'; by default library when both reports
            have map file data, else file
        show_all: Show all groups and symbols instead of the largest changes
    """
    changes = compare_symbols(old['symbols'], new['symbols'])
    return "\n".join([
        *_format_regions(old, new),
        *_format_groups(old, new, group_by, show_all),
        *_format_symbols(changes, show_all)])
