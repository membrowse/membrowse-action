"""Human-readable comparison of two memory reports."""

from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

from ..analysis.comparison import compare_symbols
from .formatter import region_used_sizes
from .grouping import (
    GROUP_BY_FILE, GROUP_BY_LIBRARY, RegionGrouper, default_group_by, is_lto_object,
    name_libraries, shared_source_names)

BAR_WIDTH = 40
TOP_GROUPS = 15
TOP_SYMBOLS = 20

Report = Dict[str, Any]


def _title(text: str) -> List[str]:
    return [text, "=" * len(text), ""]


def _shorten(text: str, width: int) -> str:
    return text[:width - 3] + "..." if len(text) > width else text


def _percent(used: int, limit: Optional[int]) -> str:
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


def _default_group_by(old: Report, new: Report) -> str:
    """Library when it says something about both reports, else file."""
    if any(default_group_by(r['symbols']) != GROUP_BY_LIBRARY for r in (old, new)):
        return GROUP_BY_FILE
    if any(is_lto_object(s.get('object_file') or '') for s in old['symbols'] + new['symbols']):
        return GROUP_BY_FILE
    return GROUP_BY_LIBRARY


def _source_name(symbol: Dict[str, Any], names: Dict[str, str]) -> str:
    return names.get(symbol.get('source_path') or '') or symbol.get('source_file') or ''


def _with_shared_names(old: Report, new: Report) -> Tuple[Report, Report]:
    """Copy the reports with names of files and libraries that match up."""
    names = shared_source_names(old['symbols'], new['symbols'])
    old, new = ({**r, 'symbols': [{**s, 'source_file': _source_name(s, names)}
                                  for s in r['symbols']]} for r in (old, new))
    name_libraries(old['symbols'], new['symbols'])
    return old, new


def _group_changes(old: Tuple[RegionGrouper, Dict[str, Any]],
                   new: Tuple[RegionGrouper, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Change of one region per group, largest first. Adds up to the
    change of the region's sections."""
    old_groups, new_groups = (grouper.region_totals(region) for grouper, region in (old, new))
    changes = {name: new_groups[name] - old_groups[name]
               for name in old_groups.keys() | new_groups.keys()}
    old_total, new_total = (sum(s.get('size', 0) for s in region.get('sections') or [])
                            for _, region in (old, new))
    changes["(no symbol)"] = new_total - old_total - sum(changes.values())
    return [{'name': name, 'change': change}
            for name, change in sorted(changes.items(), key=lambda c: (-abs(c[1]), c[0]))
            if change]


def compare_reports(old: Report, new: Report, group_by: Optional[str] = None) -> Dict[str, Any]:
    """Compare two reports.

    Args:
        old: Report to compare with
        new: Report of the newer build
        group_by: 'library' or 'file'; by default library when both reports
            have map file data and neither is of an LTO build, else file

    Returns:
        JSON-serializable dict with all ``regions``, their changed ``groups``,
        and the ``symbols`` that were added, removed, modified or moved. The
        limit of a region that a report does not have is None.
    """
    group_by = group_by or _default_group_by(old, new)
    named_old, named_new = _with_shared_names(old, new)
    old_grouper, new_grouper = (
        RegionGrouper(named_old, group_by), RegionGrouper(named_new, group_by))
    old_layout, new_layout = old['memory_layout'], new['memory_layout']
    old_used, new_used = region_used_sizes(old_layout), region_used_sizes(new_layout)

    regions = []
    for name in sorted({**old_layout, **new_layout}, key=lambda n: (
            new_layout.get(n) or old_layout[n]).get('address') or 0):
        before, after = old_used.get(name, 0), new_used.get(name, 0)
        regions.append({
            'name': name,
            'old_used': before,
            'new_used': after,
            'change': after - before,
            'old_limit': old_layout[name].get('limit_size', 0) if name in old_layout else None,
            'new_limit': new_layout[name].get('limit_size', 0) if name in new_layout else None,
            'groups': _group_changes((old_grouper, old_layout.get(name, {})),
                                     (new_grouper, new_layout.get(name, {}))),
        })
    return {
        'regions': regions,
        'group_by': group_by,
        'symbols': compare_symbols(old['symbols'], new['symbols'])._asdict(),
    }


def _format_regions(regions: List[Dict[str, Any]]) -> List[str]:
    """Used size of every region that changed."""
    header = (f"{'Region':<20} {'Old':>12}  {'New':>12}  {'Change':>12}  "
              f"{'Utilization (+ added, - freed)'}")
    lines = [header, "-" * (64 + BAR_WIDTH + 18)]
    for region in regions:
        before, after = region['old_used'], region['new_used']
        old_limit, new_limit = region['old_limit'], region['new_limit']
        if before == after and old_limit == new_limit:
            continue
        note = ""
        if old_limit is None:
            note = "  new region"
        elif new_limit is None:
            note = "  removed region"
        elif old_limit != new_limit:
            note = f"  size {old_limit:,} -> {new_limit:,}"
        usage = _change_bar(before, after, new_limit or old_limit or 0)
        lines.append(
            f"{region['name']:<20} {before:>12,}  {after:>12,}  {region['change']:>+12,}  "
            f"{usage} {_percent(before, old_limit)} -> {_percent(after, new_limit)}{note}")
    if len(lines) == 2:
        return ["No region changed in size.", ""]
    return lines + [""]


def _format_groups(regions: List[Dict[str, Any]], group_by: str, show_all: bool) -> List[str]:
    """Change of each region per library or source file."""
    lines = []
    for region in regions:
        rows = [(g['name'], g['change']) for g in region['groups']]
        if not rows:
            continue
        if not show_all and len(rows) > TOP_GROUPS + 1:
            rest = rows[TOP_GROUPS:]
            rows = rows[:TOP_GROUPS] + [(f"({len(rest)} more)", sum(d for _, d in rest))]
        lines += _title(f"{region['name']} by {group_by}")
        for group, delta in rows:
            if len(group) > 58:
                group = "..." + group[-55:]
            lines.append(f"{group:<60} {delta:>+12,}")
        lines.append("")
    return lines


def _symbol_rows(changes: Dict[str, List[Dict[str, Any]]]
                 ) -> List[Tuple[int, int, str, Dict[str, Any]]]:
    """(old size, new size, kind, symbol) of symbols that changed in size."""
    rows = [(0, s.get('size') or 0, 'added', s) for s in changes['added']]
    rows += [(s.get('size') or 0, 0, 'removed', s) for s in changes['removed']]
    rows += [(s['old']['size'] or 0, s.get('size') or 0, 'changed', s)
             for s in changes['modified'] if 'size' in s['old']]
    rows = [row for row in rows if row[0] != row[1]]
    return sorted(rows, key=lambda r: (-abs(r[1] - r[0]), r[3]['name'], r[2]))


def _format_symbols(changes: Dict[str, List[Dict[str, Any]]], names: Dict[str, str],
                    show_all: bool) -> List[str]:
    """Symbols that were added, removed or changed in size."""
    rows = _symbol_rows(changes)
    counts = Counter(kind for _, _, kind, _ in rows)
    summary = (f"{counts['added']} added, {counts['removed']} removed, "
               f"{counts['changed']} changed in size, {len(changes['moved'])} moved")
    if not rows:
        return ["No symbol changed in size.", "", summary, ""]
    shown = rows if show_all else rows[:TOP_SYMBOLS]
    lines = _title("Symbols" if len(shown) == len(rows)
                   else f"Top {TOP_SYMBOLS} Symbol Changes")
    header = (f"{'Name':<40} {'Change':>10}  {'Old':>10}  {'New':>10}  {'':<8} "
              f"{'Section':<20} {'Source':<30}")
    lines += [header, "-" * len(header)]
    for before, after, kind, symbol in shown:
        source = _source_name(symbol, names)
        source = "..." + source[-25:] if len(source) > 28 else source
        lines.append(
            f"{_shorten(symbol['name'], 38):<40} "
            f"{after - before:>+10,}  {before:>10,}  {after:>10,}  {kind:<8} "
            f"{_shorten(symbol['section'], 18):<20} {source}".rstrip())
    return lines + ["", summary, ""]


def format_comparison(old: Report, new: Report, group_by: Optional[str] = None,
                      show_all: bool = False) -> str:
    """Format what changed from one report to another.

    Args:
        old, new, group_by: See compare_reports()
        show_all: Show all groups and symbols instead of the largest changes
    """
    comparison = compare_reports(old, new, group_by)
    names = shared_source_names(old['symbols'], new['symbols'])
    return "\n".join([
        *_format_regions(comparison['regions']),
        *_format_groups(comparison['regions'], comparison['group_by'], show_all),
        *_format_symbols(comparison['symbols'], names, show_all)])
