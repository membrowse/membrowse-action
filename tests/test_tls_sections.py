"""Zero-initialized thread-local data (.tbss) and region usage.

.tbss only describes what each thread allocates. GNU ld gives it an address
but no space there; LLD reserves the address range. The fixtures are one
object linked by both, with 64 bytes of .tbss in flash. The expected sizes
are what each linker prints with --print-memory-usage (tls/build.sh).
"""

from pathlib import Path

import pytest

from membrowse.commands.report import generate_report

FIXTURES = Path(__file__).parent / 'fixtures' / 'tls'


@pytest.mark.parametrize('elf, flash_used, tbss_size', [
    ('tls.elf', 60, 0),
    ('tls-lld.elf', 124, 64),
])
def test_usage_matches_the_linker(elf, flash_used, tbss_size):
    """Region usage is the linker's own, and initialized TLS data counts."""
    layout = generate_report(
        str(FIXTURES / elf), str(FIXTURES / 'tls.ld'))['memory_layout']
    sizes = {s['name']: s['size'] for s in layout['FLASH']['sections']}

    assert layout['FLASH']['used_size'] == flash_used
    assert layout['RAM']['used_size'] == 8
    assert sizes['.tbss'] == tbss_size
    assert sizes['.tdata'] == 4


def test_thread_local_symbols_are_still_reported():
    """The symbol keeps its size and a section that is in the layout."""
    report = generate_report(str(FIXTURES / 'tls.elf'), str(FIXTURES / 'tls.ld'))
    symbol = next(s for s in report['symbols'] if s['name'] == 'tls_zero')
    assert (symbol['section'], symbol['size']) == ('.tbss', 64)
