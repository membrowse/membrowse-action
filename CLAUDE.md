# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

MemBrowse GitHub Actions is a collection of GitHub Actions for analyzing memory usage in embedded firmware and uploading reports to the MemBrowse SaaS platform. The repository contains two main actions:

- **pr-action**: Analyzes memory usage in pull requests and push events
- **onboard-action**: Performs historical analysis across multiple commits for onboarding

## Command-Line Interface

### Unified CLI (`membrowse`)

MemBrowse provides a single `membrowse` command with subcommands for different operations:

#### `membrowse report` - Generate Memory Footprint Reports

Core analysis tool that generates memory footprint reports from ELF files and linker scripts.

**Local Mode (Default)** - Generate memory report without Git metadata or uploading:
```bash
# Minimal usage - outputs human-readable report (only warnings/errors shown)
membrowse report firmware.elf "linker.ld"

# Output as JSON instead
membrowse report firmware.elf "linker.ld" --json

# Split each region's usage by library (the default with a map file) or source file
membrowse report firmware.elf "linker.ld" --map-file firmware.map --group-by library

# Show what changed since a report saved with --json-file
membrowse report firmware.elf "linker.ld" --compare before.json

# The same for two saved reports
membrowse compare old.json new.json

# Save JSON to file
membrowse report firmware.elf "linker.ld" --json > report.json

# Human-readable report on stdout and the full JSON in a file, in one run
membrowse report firmware.elf "linker.ld" --json-file report.json

# With verbose output to see progress
membrowse -v INFO report firmware.elf "linker.ld"

# Multiple linker scripts
membrowse report firmware.elf "mem.ld sections.ld"
```

**Note**: By default, output is human-readable and INFO-level messages are logged (one line per upload). Use `-v DEBUG` before the subcommand for detailed progress, or `-v WARNING` to suppress INFO messages.

**Upload Mode** - Upload report to MemBrowse platform:
```bash
# Upload without Git metadata
membrowse report firmware.elf "linker.ld" --upload \
    --api-key "$API_KEY" \
    --target-name "esp32" \
    --api-url "https://membrowse.com"

# Upload with Git metadata (manual)
membrowse report firmware.elf "linker.ld" --upload \
    --api-key "$API_KEY" \
    --target-name "stm32f4" \
    --api-url "https://membrowse.com" \
    --commit-sha "abc123" \
    --branch-name "main" \
    --repo-name "my-repo"
```

**GitHub Actions Mode** - Automatically detect Git metadata from GitHub environment:
```bash
# Auto-detects Git metadata from GitHub environment
membrowse report firmware.elf "linker.ld" --upload --github \
    --target-name "esp32" \
    --api-key "$API_KEY" \
    --api-url "https://membrowse.com"
```

**Exit codes:** 0 on success, 3 when the upload succeeded but a budget or limit is exceeded (not with `--dont-fail-on-alerts`), 1 on any error (upload or API failure, missing ELF, unparsable linker script); 2 is argparse's bad-arguments code. The report action fails the job on 3 and, unless `fail_on_error: true`, turns any other failure into a `::warning::` and passes, so a MemBrowse problem never blocks a customer's CI (the metrics action does the same). The onboard and comment actions fail on errors.

**Modes:**
- **Local mode (default)**: Generates human-readable report to stdout (use `--json` for JSON output)
- **Upload mode**: Uploads report to MemBrowse platform (requires `--upload` flag), auto-detects Git metadata from local git
- **GitHub mode**: Use `--github` with `--upload` to detect Git metadata from GitHub Actions environment variables instead of local git

**Key Features:**
- Git metadata is auto-detected by default when uploading (use `--no-git` to disable)
- Target name only required when uploading
- All Git metadata is optional

#### `membrowse summary` - Fetch Memory Summary for a Commit

Fetches a consolidated memory summary for a given commit from the MemBrowse API and renders it as markdown (for PR comments).

```bash
# Render summary as markdown (default template)
membrowse summary <commit-sha> --api-key "$API_KEY"

# Output raw JSON response
membrowse summary <commit-sha> --api-key "$API_KEY" --json

# Use custom Jinja2 template
membrowse summary <commit-sha> --api-key "$API_KEY" --template path/to/template.j2

# Custom API URL
membrowse summary <commit-sha> --api-key "$API_KEY" --api-url "https://api.membrowse.com"
```

Used by the `comment-action` to post consolidated PR comments that summarize memory changes across all targets for a commit.

Exit codes: 0 on success, 2 when MemBrowse has no report for the commit (the API's "No reports found" 404, e.g. a build the workflow skipped), 4 when its reports are still pending (uploads queued behind a base build that has not reported; `--wait SECONDS`, default 300, asks again every 30 seconds first) or may be (servers before that answer say "Resource not found" for both), 1 on any other error. On 4 the `comment-action` passes with a `::warning::` and touches neither the comment nor an open review. The `comment-action` posts nothing on 2 and, with `request_changes`, dismisses an open MemBrowse review (`github_comment --no-report`), unless the `workflow_run` that triggered it failed.

#### `membrowse onboard` - Historical Analysis

Analyzes memory footprints across multiple historical commits and uploads them to the MemBrowse platform:
```bash
# Analyze last 50 commits with linker scripts
membrowse onboard 50 "make clean && make" build/firmware.elf \
    stm32f4 "$API_KEY" https://membrowse.com --ld-scripts "linker.ld"

# Without linker scripts (uses default Code/Data regions)
membrowse onboard 50 "make clean && make" build/firmware.elf \
    stm32f4 "$API_KEY"

# ESP-IDF project (API URL is optional, defaults to https://api.membrowse.com)
membrowse onboard 25 "idf.py build" build/firmware.elf \
    esp32 "$API_KEY" --ld-scripts "build/esp-idf/esp32/esp32.project.ld"

# Binary search mode: minimize builds by detecting memory change points
# Only builds endpoints and midpoints, marks unchanged ranges as identical
membrowse onboard 50 "make clean && make" build/firmware.elf \
    stm32f4 "$API_KEY" --binary-search

# Dry-run mode: build and analyze but skip uploading (for testing)
membrowse onboard 50 "make clean && make" build/firmware.elf \
    stm32f4 "$API_KEY" --dry-run

# Combine dry-run with binary search
membrowse onboard 50 "make clean && make" build/firmware.elf \
    stm32f4 "$API_KEY" --binary-search --dry-run
```

### Performance Options

#### --skip-line-program flag

Skips DWARF line program processing for faster analysis at the cost of reduced source file coverage.

**When to use:**
- ✅ Build speed is critical (CI/CD, iterative development)
- ✅ 88% coverage acceptable (ARM) or 65% (ESP32)
- ✅ Large firmware (>10MB) with slow processing

**When to avoid:**
- ❌ Need 100% symbol coverage
- ❌ Processing time not a concern (<10s)
- ❌ Detailed profiling of compiler-optimized code

**Performance impact:**
- ARM Cortex-M (STM32): 9.3s → 7.1s (24% faster), 97% → 88% coverage
- Xtensa (ESP32): 30.1s → 20.8s (31% faster), 76% → 65% coverage

See `SKIP_LINE_PROGRAM_SUMMARY.md` for detailed analysis.

#### --source-root DIR

Symbols' `source_file` is reported relative to this directory (e.g. `src/portable/synopsys/dwc2/dcd_dwc2.c`), which tells same-named files apart and matches the paths a repository uses itself. Off by default: every file is reported by basename. Files outside the root (toolchain headers, libc) are reported by basename too; a DWARF path the compiler already recorded relative to the build (`-ffile-prefix-map=/path/repo=.`) is reported as recorded. A WARNING is logged when a root is set but no DWARF path lies under it (firmware built from another checkout or container mount). The platform keys symbol identity on `source_file`, so the first upload after turning this on reports in-repo symbols as moved. The DWARF paths come from `analysis/dwarf.py` (compilation directory joined with the file table's directories), shared path forms live in `analysis/paths.py`, and the paths are relativized in `analysis/sources.py`.

#### --exclude-alignment

Takes the padding of explicit `. = ALIGN(n)` statements inside output sections off the section sizes, so region usage and PR diffs follow the real code/data size instead of jumping in steps of the alignment (action input `exclude_alignment: true`, on `report` and `onboard`). Off by default. Only padding at the end of an output section is taken: an ALIGN followed by more content (input sections, data statements, reservations) stays counted, since shrinking the section would leave that content past its end. With a GNU LD `--map-file` it is exact: each `*fill*` line directly below a `. = ALIGN (...)` line (`MapFileParser.alignment_fill` in `analysis/ldmap_parser.py`); fill between objects and from reservations (`. = . + N`) stays counted. An LLD map is exact too: the size column of each `. = ALIGN ( ... )` row (`LLDMapFileParser.alignment_fill`). The map is read once, by `MapFileResolver.from_file(..., alignment=True)`. IAR has no in-section ALIGN padding (ICF `alignment` only aligns a block's start; `ielftool --fill` output is already skipped as `FillN` sections), so an IAR map or IAR toolchain excludes nothing. Without a map file, or with one in a format that is not recognized (TI, armlink, SEGGER, empty), a WARNING is logged and the padding is estimated from the ELF (`analysis/alignment.py`): the uniform trailing bytes after a section's last symbol, when the section end is aligned to ≥16 bytes and the gap is smaller than that alignment. Symbol-less trailing data (string literals) can be over-counted by a few bytes; sections without content markers and NOBITS sections (no bytes to tell a reservation from padding) are left alone. Sections keep their addresses; only `size`/`end_address` shrink. The report JSON does not record the excluded bytes (the platform schema rejects unknown fields), so turning the flag on shows as a one-time usage drop in a project's history. Fixtures: `tests/fixtures/alignment` holds GNU ld and LLD builds of the same firmware (rebuild with its `build.sh`).

#### --partition-table PATH (ESP-IDF)

Measures an ESP-IDF app's flash against its app partition instead of the MMU windows its linker scripts declare (action input `partition_table`, on `report` and `onboard`; `--partition-name`/`partition_name` picks a slot). Opt-in per target: without it the report is unchanged, even when a `partitions.bin` sits next to the ELF, because the switch changes a target's regions. The ESP-IDF `memory.ld` describes the address windows flash is mapped through (`iram0_2_seg`/`drom0_0_seg` on the ESP32, S2, S3 and C3; `irom_seg`/`drom_seg` over one shared window on C5, C6 and P4), which are as large as the MMU can map (3.3 MB to 64 MB), while the image must fit the smallest app slot of the partition table (the same rule as ESP-IDF's `check_sizes.py`). When the app slots differ in size (meshtastic keeps a 640 KB `flashApp` OTA loader next to its 2.3 MB `app`) the smallest is still chosen but a warning says to set `--partition-name`; PlatformIO measures against `ota_0` instead. `analysis/esp_partition.py` reads the compiled table (32-byte entries, `AA 50` magic), finds the window regions by content (the regions the `.flash.*` sections were mapped to, plus regions declared over the same range; a writable twin such as the S3's `extern_ram_seg` is kept for its RAM sections; `*dummy` sections in the windows, NOLOAD placeholders that reserve the window's addresses such as `.flash_rodata_dummy` and `.ext_ram.dummy`, are dropped) and replaces them with one `app_partition` region. Its sections are the image as esptool's `elf2image` writes it: PROGBITS and init/fini array sections at a nonzero address, padded to 4 bytes and merged when contiguous, flash segments at the file offset matching their address within an MMU page (page size from the app descriptor's `mmu_page_size`, 64 KB if unset), the app descriptor's segment first, gaps filled with pieces of RAM segments, the original ESP32's 0x24-byte tail pad, then the checksum and SHA-256. Each section entry carries its physical flash address; headers, padding, checksum and digest are one `esp_image_overhead` entry at the image start, so `used_size` equals the `.bin` size. A signed app (Secure Boot V2 scheme, detected by `esp_secure_boot_verify_sbv2_signature_block` or `esp_secure_boot_get_signature_blocks_for_running_app` in the symbol table, both from the file ESP-IDF compiles in with `CONFIG_SECURE_SIGNED_APPS`; an app without OTA keeps only the second, since `--gc-sections` drops the verifier) also gets esptool's `--secure-pad-v2` padding segment, so the image ends on a page boundary, as `esp_signing_padding`, and the 4 KB signature sector as `esp_signature_sector`, so `used_size` equals the signed `.bin`. Secure Boot V1 signing (original ESP32 only) is not modelled. Errors (`EspPartitionError`: missing or unreadable table, no app slot, ELF without `.flash.appdesc`, no linker scripts) fail `report`; during `onboard` they make that commit a failed build instead of aborting, so a target's history never mixes the two layouts. Fixtures: `tests/fixtures/esp-idf` holds ESP-IDF 6.0.3 builds for ESP32, S3, C6, P4 and an OTA table, a signed C3 build, and a PlatformIO Arduino build, each with the real `.bin`'s size and segment table in `image.json`.

## Testing

### Run Tests
```bash
python -m pytest tests/
```

### Run Specific Tests
```bash
# Run a specific test file
python -m pytest tests/test_memory_regions.py -v

# Run a specific test class
python -m pytest tests/test_memory_analysis.py::TestMemoryAnalysis -v

# Run with verbose output and stop on first failure
python -m pytest tests/ -v -x
```

### Prerequisites
Install required system dependencies:
```bash
# Install C compiler (required for tests)
sudo apt-get install gcc                    # Standard GCC
# OR for ARM targets
sudo apt-get install gcc-arm-none-eabi      # ARM cross-compiler

# Python dependencies are declared in pyproject.toml
pip install -e .
```

### Test Structure
- Tests use mock ELF files and linker scripts in `tests/` directory
- Integration tests validate the complete `collect_report.sh` workflow
- Memory region parsing tests verify linker script parsing accuracy
- ELF analysis tests validate symbol extraction and architecture detection

## Architecture Overview

### Package Structure
The codebase is organized as a proper Python package:

```
membrowse/                          # Main Python package
├── __init__.py                     # Public API exports
│
├── core/                           # Core coordination
│   ├── __init__.py
│   ├── cli.py                      # CLI interface
│   ├── generator.py                # Memory report generation
│   ├── analyzer.py                 # Main ELF analysis coordination
│   ├── models.py                   # Data classes (MemoryRegion, Symbol, etc.)
│   └── exceptions.py               # Exception hierarchy
│
├── analysis/                       # Analysis components
│   ├── __init__.py
│   ├── dwarf.py                    # DWARF debug information processing
│   ├── line_sequences.py           # DWARF line rows grouped into sequences
│   ├── sources.py                  # Source file resolution
│   ├── symbols.py                  # ELF symbol extraction
│   ├── sections.py                 # ELF section analysis
│   ├── relocatable.py              # Section addresses for .ko/.o files
│   └── mapper.py                   # Section-to-region mapping
│
├── linker/                         # Linker script parsing
│   ├── __init__.py
│   ├── parser.py                   # Linker script parser (library)
│   ├── cli.py                      # Linker parser CLI
│   └── elf_info.py                 # ELF architecture detection
│
├── api/                            # API client
│   ├── __init__.py
│   └── client.py                   # Report upload & summary fetch
│
├── cli.py                          # Main CLI entry point
│
├── commands/                       # CLI subcommands
│   ├── __init__.py
│   ├── report.py                   # 'report' subcommand
│   ├── summary.py                  # 'summary' subcommand
│   └── onboard.py                  # 'onboard' subcommand
│
├── utils/                          # Utilities
│   ├── __init__.py
│   ├── git.py                      # Git metadata detection
│   ├── github_comment.py           # PR comment posting (create/update)
│   ├── summary_formatter.py        # Summary API response → template context
│   └── templates/                  # Jinja2 templates for PR comments
│       └── default_comment.j2      # Default PR comment template
│
scripts/                            # Shell wrappers
└── membrowse                       # Main CLI wrapper (calls membrowse.cli)
```

### CLI Architecture

**`membrowse` command** - Unified CLI interface:
- Single entry point with subcommands (`report`, `summary`, `onboard`)
- Python-based with proper argument parsing and error handling
- Shell wrapper provides seamless installation via pyproject.toml

**`membrowse report`** - Core analysis command:
- Parses linker scripts to extract memory regions
- Analyzes ELF files to generate memory footprint reports
- Outputs human-readable report to stdout (use `--json` for JSON), or uploads to platform with `--upload`
- Git metadata is auto-detected by default when uploading (use `--no-git` to disable)
- `--github` flag uses GitHub-specific Git metadata detection from environment variables

**`membrowse summary`** - Fetch and render commit summary:
- Fetches consolidated memory summary from API for a given commit SHA
- Renders markdown via Jinja2 templates (default or custom)
- Used by `comment-action` to post PR comments

**`membrowse onboard`** - Historical analysis command:
- Iterates through N commits, checking out each one
- Builds firmware at each commit
- Automatically extracts Git metadata for each commit
- Uploads memory footprint reports with full commit context

### Action Structure
Three GitHub Actions are provided:
- **`action.yml`** (root): Main action — builds ELF, runs `membrowse report --upload`, outputs report JSON
- **`comment-action/`**: Posts consolidated PR comment — fetches summary from API via `membrowse summary` and posts/updates a PR comment
- **`onboard-action/`**: Historical analysis — iterates commits and uploads reports

### Key Processing Flow
1. **Architecture Detection**: `linker/elf_info.py` analyzes ELF files to determine target architecture (ARM, Xtensa, RISC-V, etc.)
2. **Linker Script Parsing**: `linker/parser.py` parses GNU LD linker scripts using architecture-specific strategies
3. **Memory Analysis**: The modular analysis system combines ELF analysis with memory regions to generate comprehensive reports
4. **Report Upload**: `api/client.py` sends reports to MemBrowse platform (optional)
5. **PR Comment**: `comment-action` fetches summary via `api/client.py` → renders with Jinja2 templates → posts via GitHub CLI

### Advanced Features
- **DWARF Debug Info**: Extracts source file mappings from debug symbols (prioritizes definition locations over declarations)
- **Multi-Architecture Support**: Handles different embedded platforms (STM32, ESP32, Nordic, etc.)
- **Expression Evaluation**: Safely evaluates linker script expressions and variables
- **Hierarchical Memory Regions**: Supports parent-child memory region relationships

## Architecture-Specific Parsing

The system automatically detects target architecture from ELF files and applies appropriate parsing strategies:

- **ESP32/ESP8266**: Handles Xtensa-specific linker script patterns and variables
- **STM32/ARM**: Processes standard ARM Cortex-M memory layouts  
- **Nordic nRF**: Supports SoftDevice and bootloader-aware memory regions
- **RISC-V**: Handles QEMU and embedded RISC-V targets

## Memory Region Validation

The parser includes intelligent validation that:
- Detects hierarchical memory relationships (e.g., FLASH parent with FLASH_APP child)
- Validates region overlaps and containment
- Provides architecture-specific default variables
- Handles complex linker script expressions with variable substitution

## Development Commands

### Code Quality
```bash
# Run pylint on membrowse package
pylint membrowse/

# Run pylint on tests
pylint tests/

# Check all Python code with scores
pylint membrowse/ tests/ --score=yes
```

### Manual Testing
```bash
# Test linker script parsing
python -m membrowse.linker.cli path/to/linker.ld

# Test report command - local mode (no Git, no upload)
membrowse report firmware.elf "linker1.ld linker2.ld"

# Test report command - JSON output saved to file
membrowse report firmware.elf "linker1.ld linker2.ld" --json > report.json

# Test report command - upload mode
membrowse report firmware.elf "linker.ld" --upload \
    --api-key "$API_KEY" \
    --target-name "stm32f4" \
    --api-url "https://membrowse.com" \
    --commit-sha "$(git rev-parse HEAD)" \
    --branch-name "$(git branch --show-current)"

# Test report command - GitHub mode (auto-detects Git metadata from GitHub environment)
membrowse report firmware.elf "linker.ld" --upload --github \
    --target-name "esp32" \
    --api-key "$API_KEY"

# Test onboard command (analyzes and uploads historical commits)
membrowse onboard 10 "make build" build/firmware.elf \
    stm32f4 "$API_KEY" https://membrowse.com --ld-scripts "src/linker.ld"
```

## Common Patterns

### Linker Script Support
The system handles various linker script formats:
- Standard GNU LD syntax with ORIGIN/LENGTH
- ESP-IDF style without parenthetical attributes
- Variable-based expressions and DEFINED() conditionals
- Architecture-specific memory layouts

### Error Handling
- Graceful degradation when DWARF debug info is unavailable
- Fallback strategies for unsupported linker script patterns
- Comprehensive logging for debugging parsing issues
- Validation warnings for unusual memory configurations