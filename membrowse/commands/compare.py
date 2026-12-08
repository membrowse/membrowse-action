"""Compare subcommand - shows what changed between two saved reports."""

import argparse
import json
import logging
from typing import Any, Dict, Optional

from ..utils.compare_formatter import compare_reports, format_comparison
from ..utils.grouping import GROUP_BY_CHOICES

logger = logging.getLogger(__name__)


def add_compare_parser(subparsers) -> argparse.ArgumentParser:
    """Add 'compare' subcommand parser."""
    parser = subparsers.add_parser(
        'compare',
        help='Compare two reports saved as JSON',
        description=(
            'Show what changed between two builds: the usage of each memory region,\n'
            'the libraries or source files behind it, and the symbols.\n\n'
            'Both files are reports written by "membrowse report --json-file". Create\n'
            'them with the same MemBrowse version and the same options.'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
examples:
  membrowse report v1.elf v1.ld --map-file v1.map --json-file v1.json
  membrowse report v2.elf v2.ld --map-file v2.map --json-file v2.json
  membrowse compare v1.json v2.json

  # Fail when a region grew by 1 KiB or more
  membrowse compare v1.json v2.json --json | jq -e '.regions | all(.change < 1024)'

  # Compare the current build with a saved report in one step
  membrowse report firmware.elf linker.ld --compare before.json
        """
    )
    parser.add_argument('old', help='JSON report of the old build')
    parser.add_argument('new', help='JSON report of the new build')
    parser.add_argument(
        '--group-by', choices=GROUP_BY_CHOICES, default=None,
        help='Split the change of each region by library or by source file. '
             'Default: library when both reports were made with --map-file '
             'and not from LTO builds, else file.')
    parser.add_argument(
        '--all-symbols', action='store_true',
        help='Show all changed symbols and groups instead of the largest changes')
    parser.add_argument(
        '--json', action='store_true',
        help='Output the comparison as JSON, with all regions, changed groups and symbols')
    return parser


def load_report(path: str) -> Dict[str, Any]:
    """Read a report written by 'membrowse report --json-file'.

    Raises:
        ValueError: If the file cannot be read or is not a report
    """
    try:
        with open(path, encoding='utf-8') as f:
            report = json.load(f)
    except (OSError, ValueError) as e:
        raise ValueError(f"Cannot read report {path}: {e}") from e
    if (not isinstance(report, dict)
            or not isinstance(report.get('memory_layout'), dict)
            or not isinstance(report.get('symbols'), list)):
        raise ValueError(f"{path} is not a report written by 'membrowse report --json-file'")
    return report


def print_comparison(old: Dict[str, Any], new: Dict[str, Any], group_by: Optional[str],
                     show_all: bool, as_json: bool) -> None:
    """Print what changed between two reports, as text or JSON."""
    if as_json:
        print(json.dumps(compare_reports(old, new, group_by), indent=2))
    else:
        print(format_comparison(old, new, group_by, show_all))


def run_compare(args: argparse.Namespace) -> int:
    """Execute the compare subcommand. Returns the exit code."""
    try:
        old, new = load_report(args.old), load_report(args.new)
    except ValueError as e:
        logger.error("%s", e)
        return 1
    print_comparison(old, new, args.group_by, args.all_symbols, args.json)
    return 0
