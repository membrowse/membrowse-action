"""Build template context from summary API responses.

Shared helpers for enriching regions/sections/alerts/files are used by both
this module (summary mode) and github_comment.py (file mode).
"""

from __future__ import annotations

import html
import math
from pathlib import Path
from typing import Any, NamedTuple, Optional

from jinja2 import Environment, FileSystemLoader

from .budget_alerts import INCREASE_THRESHOLD, iter_budget_alerts


# ── Shared helpers ──────────────────────────────────────────────────

def delta_str(delta: int) -> str:
    """A signed, thousands-separated delta: +1,024 or -12."""
    return f"+{delta:,}" if delta >= 0 else f"{delta:,}"


def enrich_regions(regions_data: dict) -> list[dict]:
    """Filter to changed regions and add computed delta/utilization fields."""
    regions = []
    for region in regions_data.get('modified', []):
        used_size = region.get('used_size', 0)
        old_used = region.get('old', {}).get('used_size')
        if old_used is None or old_used == used_size:
            continue
        delta = used_size - old_used
        delta_pct = (delta / old_used * 100) if old_used > 0 else 0
        limit_size = region.get('limit_size', 0)
        regions.append({
            **region,
            'delta': delta,
            'delta_str': delta_str(delta),
            'delta_pct_str': f"+{delta_pct:.1f}%" if delta >= 0 else f"{delta_pct:.1f}%",
            'utilization_pct': (used_size / limit_size * 100)
                               if limit_size > 0 else 0,
        })
    return regions


def enrich_sections(sections_data: dict) -> tuple[list[dict], dict[str, list[dict]]]:
    """Filter to changed sections, add delta fields, and group by region.

    Returns:
        (sections, sections_by_region)
    """
    sections: list[dict] = []
    sections_by_region: dict[str, list[dict]] = {}
    for section in sections_data.get('modified', []):
        current_size = section.get('size', 0)
        old_size = section.get('old', {}).get('size')
        if old_size is None or old_size == current_size:
            continue
        delta = current_size - old_size
        enriched = {
            **section,
            'delta': delta,
            'delta_str': delta_str(delta),
        }
        sections.append(enriched)
        region_name = section.get('region', 'Unknown')
        sections_by_region.setdefault(region_name, []).append(enriched)
    return sections, sections_by_region


def process_alerts(alerts_data: dict | None) -> list[dict]:
    """Convert raw budget alert data to list of dicts."""
    budgets = alerts_data.get('budgets', []) if alerts_data else []
    # is_growth: an increase threshold's usage is the region's growth.
    return [{**alert._asdict(), 'is_growth': alert.budget_name == INCREASE_THRESHOLD}
            for alert in iter_budget_alerts(budgets)]


# ── Minimum change ──────────────────────────────────────────────────

class ChangeThreshold(NamedTuple):
    """The smallest region change worth reporting (min_change): ``value``
    bytes, or ``value`` percent of the region's previous usage."""
    value: float
    percent: bool = False

    def __str__(self) -> str:
        return f"{self.value:g}%" if self.percent else f"{self.value:g} bytes"

    @property
    def label(self) -> str:
        """The threshold as a PR comment shows it: 73 B, 2,048 B, 0.5%."""
        return f"{self.value:g}%" if self.percent else f"{self.value:,g} B"


def region_reaches(region: dict, threshold: ChangeThreshold) -> bool:
    """True if one changed region (from enrich_regions) moved by at least threshold."""
    delta = abs(region.get('delta', 0))
    if not threshold.percent:
        return delta >= threshold.value
    old_used = (region.get('old') or {}).get('used_size') or 0
    if old_used <= 0:
        # Growing from nothing is an infinite relative change.
        return delta > 0
    percent = delta / old_used * 100
    # Inclusive even when float rounding lands just below the threshold:
    # 55 / 10000 * 100 is 0.5499999999999999, which must still reach 0.55%.
    return percent >= threshold.value or math.isclose(percent, threshold.value, rel_tol=1e-9)


def mark_min_change(context: dict, min_change: Optional[ChangeThreshold]) -> dict:
    """Mark which changes of a template context reach min_change, for the
    comment to leave the smaller ones out. Adds ``min_change`` (the
    threshold's label, or None), ``reaches_min_change`` to each region (True
    for every region without a threshold) and ``has_significant_changes`` to
    each target: a region reached the threshold or is over a budget limit.
    Regions and targets are kept, so templates that ignore these fields
    render as before."""
    context['min_change'] = min_change.label if min_change else None
    for target in context.get('targets', []):
        alerted = {alert.get('region') for alert in target.get('alerts', [])}
        for region in target.get('regions', []):
            region['reaches_min_change'] = (
                min_change is None or region_reaches(region, min_change))
        target['has_significant_changes'] = any(
            region['reaches_min_change'] or region.get('name') in alerted
            for region in target.get('regions', []))
    return context


# ── Per-file changes ────────────────────────────────────────────────

# A report's region type is the region's linker attributes ('rx', 'xrw', ...):
# 'w' (writable) is RAM, anything else is flash. Regions inferred from ELF
# segments carry a word instead ('FLASH', 'RAM'), and a linker script that
# declares no attributes leaves the type UNKNOWN; then the type's or the
# region's name decides. Flash hints come first so that DATA_FLASH is flash,
# and 'program' is listed so that PROGRAM is not RAM.
_FLASH_HINTS = ('flash', 'rom', 'code', 'text', 'program')
_RAM_HINTS = ('ram', 'tcm', 'ddr', 'data')
_ATTRIBUTE_CHARS = frozenset('rwxail!')
FILE_KINDS = ('flash', 'ram', 'other')


def _kind_from_name(name: str) -> str:
    lowered = name.lower()
    if any(hint in lowered for hint in _FLASH_HINTS):
        return 'flash'
    if any(hint in lowered for hint in _RAM_HINTS):
        return 'ram'
    return 'other'


def region_kind(name: str, region_type: str | None) -> str:
    """'flash' or 'ram' for a memory region; 'other' when neither its linker
    attributes nor its name tell."""
    if region_type and region_type.upper() != 'UNKNOWN':
        lowered_type = region_type.lower()
        if set(lowered_type) <= _ATTRIBUTE_CHARS:
            return 'ram' if 'w' in lowered_type else 'flash'
        kind = _kind_from_name(region_type)
        if kind != 'other':
            return kind
    return _kind_from_name(name)


def _file_entry(entry: dict, old_size: int, size: int, memory_layout: dict) -> dict:
    region = entry.get('region', 'Unknown')
    region_type = (memory_layout.get(region) or {}).get('type')
    delta = size - old_size
    return {
        'name': entry.get('name', 'Unknown'),
        'region': region,
        'kind': region_kind(region, region_type),
        'size': size,
        'old_size': old_size,
        'delta': delta,
        'delta_str': delta_str(delta),
    }


def enrich_files(files_data: dict | None, memory_layout: dict) -> list[dict]:
    """Every per-file change of a report (its ``changes.files``: added,
    removed and modified entries, one per file and region) as
    {name, region, kind, size, old_size, delta, delta_str}. Empty when the
    report carries no per-file changes."""
    if not files_data:
        return []
    entries = []
    for entry in files_data.get('added', []):
        entries.append(_file_entry(entry, 0, entry.get('size', 0), memory_layout))
    for entry in files_data.get('removed', []):
        entries.append(_file_entry(entry, entry.get('size', 0), 0, memory_layout))
    for entry in files_data.get('modified', []):
        old_size = entry.get('old', {}).get('size', 0)
        entries.append(_file_entry(entry, old_size, entry.get('size', 0), memory_layout))
    return entries


def _span(deltas: dict[str, int]) -> dict:
    """The spread of one file's delta over the targets it changed in:
    {min, max, min_build, max_build, builds} plus the two ends as strings.
    No builds when the file did not change in this kind of memory."""
    if not deltas:
        return {'min': 0, 'max': 0, 'min_str': '0', 'max_str': '0',
                'min_build': None, 'max_build': None, 'builds': 0}
    min_build = min(deltas, key=lambda target: (deltas[target], target))
    max_build = max(deltas, key=lambda target: (deltas[target], target))
    return {
        'min': deltas[min_build],
        'max': deltas[max_build],
        'min_str': delta_str(deltas[min_build]),
        'max_str': delta_str(deltas[max_build]),
        'min_build': min_build,
        'max_build': max_build,
        'builds': len(deltas),
    }


def summarize_file_changes(targets: list[dict]) -> list[dict]:
    """One row per changed source file across targets: for each kind of
    memory (flash, ram, other) the min and max of the file's delta over the
    targets it changed in, with the target of each end (``_span``), and
    ``builds``, how many targets the file changed in at all. A file's deltas
    in several regions of one kind are summed per target. Rows are sorted by
    their largest absolute delta, then by name.

    Each target is {'name': ..., 'files': enrich_files(...)}.
    """
    per_file: dict[str, dict[str, dict[str, int]]] = {}
    for target in targets:
        for entry in target['files']:
            by_target = per_file.setdefault(entry['name'], {}).setdefault(entry['kind'], {})
            by_target[target['name']] = by_target.get(target['name'], 0) + entry['delta']

    rows = []
    for name, kinds in per_file.items():
        row: dict[str, Any] = {'name': name}
        changed_in: set[str] = set()
        for kind in FILE_KINDS:
            deltas = {target: delta for target, delta in kinds.get(kind, {}).items() if delta}
            changed_in.update(deltas)
            row[kind] = _span(deltas)
        row['builds'] = len(changed_in)
        if changed_in:
            rows.append(row)
    def largest_delta(row: dict) -> int:
        return max(max(abs(row[kind]['min']), abs(row[kind]['max'])) for kind in FILE_KINDS)

    rows.sort(key=lambda row: (-largest_delta(row), row['name']))
    return rows


# ── Template filters ────────────────────────────────────────────────

# Posted comments keep loading these files from main: do not move or remove them.
_IMAGES = 'https://raw.githubusercontent.com/membrowse/membrowse-action/main/comment-action/images'
_UP = f'<img src="{_IMAGES}/up.svg" alt="▲" height="10">'
_DOWN = f'<img src="{_IMAGES}/down.svg" alt="▼" height="10">'


def colored_delta(region: dict) -> str:
    """A region's change: a red triangle up for growth, a green one down for
    shrinkage, and the number of bytes. The triangles are images because the
    GitHub mobile app shows colored text (a math expression) as its source."""
    triangle = _UP if region['delta'] > 0 else _DOWN
    return f"{triangle} {abs(region['delta']):,} B"


def size_str(size: int) -> str:
    """A size in B, KB or MB (1024-based): 512 B, 704.93 KB, 1.29 MB."""
    if size < 1024:
        return f"{size} B"
    if size < 1024 ** 2:
        return f"{size / 1024:.2f} KB"
    return f"{size / 1024 ** 2:.2f} MB"


# How full a region is, in percent, when it is marked as close to its limit.
_NEARLY_FULL = 90
_ALMOST_NO_SPACE = 95


def percent_str(percent: float) -> str:
    """A region's utilization with two decimals. 0% and 100% are kept for
    exactly empty and exactly full regions: a value that would only round to
    one of them is shown as 0.01%, 99.99% or 100.01%."""
    if percent in (0, 100):
        return f"{percent:.0f}%"
    text = f"{percent:.2f}%"
    if text == '0.00%':
        return '0.01%'
    if text == '100.00%':
        return '99.99%' if percent < 100 else '100.01%'
    return text


def utilization(region: dict) -> str:
    """How full a region is, marked yellow or red when close to its limit;
    empty without a limit."""
    if not region.get('limit_size'):
        return ''
    percent = region['utilization_pct']
    text = percent_str(percent)
    if percent >= _ALMOST_NO_SPACE:
        return f":red_circle: {text}"
    if percent >= _NEARLY_FULL:
        return f":yellow_circle: {text}"
    return text


# Sections named per region in a tooltip, to keep it and the comment short.
_TOOLTIP_SECTIONS = 5


def section_tooltip(target: dict) -> str:
    """A target's section changes as the title of a Markdown link in a table:
    a line per region, the largest changes first."""
    lines = []
    for region, sections in sorted(target['sections_by_region'].items()):
        largest = sorted(sections, key=lambda section: -abs(section['delta']))
        changes = [f"{section.get('name', 'Unknown')} {section['delta_str']} B"
                   for section in largest[:_TOOLTIP_SECTIONS]]
        if len(largest) > _TOOLTIP_SECTIONS:
            changes.append(f"{len(largest) - _TOOLTIP_SECTIONS} more")
        lines.append(f"{region}: {', '.join(changes)}")
    # Characters that would end the title or the table cell
    escaped = (html.escape(line).replace('|', '&#124;').replace('\\', '&#92;')
               for line in lines)
    return '&#10;'.join(escaped)


def by_impact(targets: list[dict]) -> list[dict]:
    """Targets over a limit first, then by their largest region change."""
    def key(target: dict) -> tuple:
        largest = max((abs(region['delta']) for region in target['regions']), default=0)
        return (not target['has_alerts'], -largest, target['name'])
    return sorted(targets, key=key)


def render_jinja2_template(template_path: str, context: dict) -> str:
    """Load and render a Jinja2 template.

    Raises:
        FileNotFoundError: If template file doesn't exist
        jinja2.TemplateError: If template has syntax errors
    """
    template_file = Path(template_path)
    if not template_file.exists():
        raise FileNotFoundError(f"Template file not found: {template_path}")

    env = Environment(
        loader=FileSystemLoader(template_file.parent),
        autoescape=False,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters.update(colored_delta=colored_delta, size_str=size_str,
                       utilization=utilization, section_tooltip=section_tooltip,
                       by_impact=by_impact)
    template = env.get_template(template_file.name)
    return template.render(**context)


# ── Summary-specific context builder ────────────────────────────────

def build_summary_template_context(
    summary_response: dict[str, Any],
    min_change: Optional[ChangeThreshold] = None,
) -> dict[str, Any]:
    """
    Build template context from summary API response.

    Args:
        summary_response: Parsed JSON from GET /summary API
        min_change: Region changes smaller than this are marked as such
            (mark_min_change)

    Returns:
        Dictionary with template variables:
        - targets: List of target data with regions, sections, alerts, files
        - has_alerts: True if any target has budget alerts
        - file_changes: Per-file rows across targets (summarize_file_changes)
        - targets_with_file_changes: How many targets changed a file
        - dashboard_url: The project's dashboard at this commit
        - min_change, and per region and target the fields of mark_min_change
    """
    data = summary_response.get('data', {})
    targets_data = data.get('targets', [])

    targets = []
    has_any_alerts = False

    for target_data in targets_data:
        changes_summary = target_data.get('changes_summary', {})
        changes = changes_summary.get('changes', {})
        alerts = process_alerts(target_data.get('alerts', {}))
        if alerts:
            has_any_alerts = True

        regions = enrich_regions(changes.get('regions', {}))
        sections, sections_by_region = enrich_sections(changes.get('sections', {}))
        files = enrich_files(changes.get('files'), changes_summary.get('memory_layout', {}))

        targets.append({
            'name': target_data.get('target_name', 'Unknown'),
            'comparison_url': target_data.get('dashboard_url'),
            'regions': regions,
            'sections': sections,
            'sections_by_region': sections_by_region,
            'symbols': {'added': [], 'removed': [], 'modified': [], 'moved': []},
            'files': files,
            'alerts': alerts,
            'has_changes': bool(regions),
            'has_alerts': bool(alerts),
            'has_file_changes': bool(files),
        })

    return mark_min_change({
        'targets': targets,
        'has_alerts': has_any_alerts,
        'file_changes': summarize_file_changes(targets),
        'targets_with_file_changes': sum(1 for target in targets if target['has_file_changes']),
        'dashboard_url': data.get('dashboard_url', ''),
    }, min_change)
