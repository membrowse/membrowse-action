# Troubleshooting

- [membrowse report fails or looks wrong](#membrowse-report-fails-or-looks-wrong)
- [PR comments not appearing](#pr-comments-not-appearing)
- [API key issues](#api-key-issues)
- [Git metadata missing](#git-metadata-missing)
- [Builds fail in CI](#builds-fail-in-ci)

## membrowse report fails or looks wrong

- **Linker parse error with undefined variable**: Add the variable via `--def VAR=VALUE`. Note the value for the `linker_vars` field in targets.json.
- **Linker script not found**: The path may be relative to a subdirectory or generated during build — check the build directory.
- **No symbols in output**: Binary was built without debug info. Add `-g` to compiler flags or use `-DCMAKE_BUILD_TYPE=RelWithDebInfo`. Sections and regions will still work, but source file attribution requires debug symbols.
- **"Unsupported binary format"**: The file is not ELF. Use `file path/to/binary` to check. Look for the intermediate ELF before any `objcopy` conversion.
- **Zero usage in all regions**: The linker scripts may define regions that don't match the ELF sections. Try running without linker scripts first (`membrowse report path/to/elf`) to see default Code/Data analysis, then compare.

## PR comments not appearing
- **Permissions**: Ensure the workflow has `pull-requests: write` permission.
- **Open-source projects**: Fork PRs cannot write comments directly. Use the fork pattern (`fork-report.yml` and `fork-comment.yml`), which comments from `workflow_run`.
- **Workflow name mismatch**: In the fork pattern, the `workflows:` value in `membrowse-comment.yml` must exactly match the `name:` field of the workflow that uploads the reports: `"MemBrowse Memory Report"` for `membrowse-report.yml`, or the existing workflow the report was added to.

## API key issues
- Verify the secret is named exactly `MEMBROWSE_API_KEY` in repository settings.
- Fork PRs do not have access to repository secrets, so `api_key` is empty in those runs. For PRs to public repositories the action uploads the report tokenless, so no API key is needed there. The `workflow_run` comment workflow then posts the comment from the base repo context, where the secret is available.

## Git metadata missing
Ensure `fetch-depth: 2` is set on the checkout step for report workflows (the parent commit is needed for diff metadata). The onboard workflow needs `fetch-depth: 0` since it iterates through historical commits. With too little history, MemBrowse cannot detect branch and commit metadata correctly.

If the commit SHA and branch are present but the commit message, author and tags are empty, the repository is probably checked out into a subdirectory (`actions/checkout` with `path:`, common in Zephyr/west projects). Set `GIT_DIR` and `GIT_WORK_TREE` on the MemBrowse step. See [zephyr.md](zephyr.md).

## Builds fail in CI
- Ensure all dependencies are in `setup_cmd`
- If the build tool rejects the Python version (common with PlatformIO/pioarduino and ESP-IDF), change `python-version` in the `Set up Python` step of the report and onboard workflows
- `No module named 'SCons.Tool.FortranCommon'` in a PlatformIO build: PlatformIO Core is too new for the platform. Pin an exact Core version in `setup_cmd` (e.g. `pip install platformio==6.1.19`)
- Check if submodules need `submodules: recursive` on the checkout step
- Verify paths are relative to repository root
