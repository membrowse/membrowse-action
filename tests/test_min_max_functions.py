"""MIN() and MAX() in linker script expressions."""

import pytest

from membrowse.linker.parser import LinkerScriptParser


def _regions(tmp_path, script):
    path = tmp_path / 'linker.ld'
    path.write_text(script, encoding='utf-8')
    regions = LinkerScriptParser([str(path)]).parse_memory_regions()
    return {name: (r['address'], r['limit_size']) for name, r in regions.items()}


def test_zephyr_esp32_dram1(tmp_path):
    """Zephyr's ESP32 linker.cmd (default.ld after the C preprocessor) places
    dram1_0_seg with MIN(); the region failed to parse before."""
    regions = _regions(tmp_path, """
procpu_dram1_org = MIN((((0x3ffe0000 + 0x8000) + 0x0C00)) + ((0 + 0)), ((0x3ffe0000 + 0x20000)));
procpu_dram1_len = ((0x3ffe0000 + 0x20000)) - procpu_dram1_org;
MEMORY
{
  dram0_0_seg(RW): org = 0x3ffb0000, len = 0x2c200
  dram1_0_seg(RW): org = procpu_dram1_org, len = procpu_dram1_len
}
""")
    assert regions['dram1_0_seg'] == (0x3ffe8c00, 0x17400)
    assert regions['dram0_0_seg'] == (0x3ffb0000, 0x2c200)


@pytest.mark.parametrize('expr, expected', [
    ('MIN(0x1000, 0x2000)', 0x1000),
    ('MAX(0x1000, 0x2000)', 0x2000),
    ('MAX(4K, 0x800) + 0x100', 0x1100),
    ('MIN(MAX(0x100, 0x200), 0x180)', 0x180),          # nested
    ('MIN((0x100 + 0x100), (0x50 * 2))', 0xA0),       # parenthesized arguments
    ('MAX ( SIZE_A , SIZE_B )', 0x3000),              # variables, spaces
    ('MIN(SIZE_LATER, 0x10000)', 0x4000),              # variable defined after use
])
def test_min_max_in_length(tmp_path, expr, expected):
    """MIN() and MAX() evaluate in assignments and region lengths."""
    regions = _regions(tmp_path, f"""
SIZE_A = 0x2000;
SIZE_B = 0x3000;
len_value = {expr};
SIZE_LATER = 0x4000;
MEMORY
{{
  FLASH (rx) : ORIGIN = 0x08000000, LENGTH = len_value
  RAM (rwx) : ORIGIN = 0x20000000, LENGTH = {expr}
}}
""")
    assert regions['FLASH'] == (0x08000000, expected)
    assert regions['RAM'] == (0x20000000, expected)


def test_min_with_origin_and_length(tmp_path):
    """Arguments can use ORIGIN() and LENGTH() of earlier regions."""
    regions = _regions(tmp_path, """
MEMORY
{
  FLASH (rx) : ORIGIN = 0x08000000, LENGTH = 256K
  APP (rx) : ORIGIN = ORIGIN(FLASH), LENGTH = MIN(LENGTH(FLASH), 128K)
}
""")
    assert regions['APP'] == (0x08000000, 128 * 1024)
