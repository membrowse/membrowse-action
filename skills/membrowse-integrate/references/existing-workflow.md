# Adding MemBrowse to a workflow that already builds the target

Reporting from the existing build avoids compiling the firmware twice per PR and keeps the project's own setup, caching and versions.

## Check that the workflow fits

- It runs on `pull_request` and on pushes to the default branch. Without the pushes there is nothing to compare PRs against.
- Its `concurrency` group does not drop runs on the default branch. If all pushes share a group, `cancel-in-progress: true` cancels the running one, and even without it GitHub keeps only one waiting run. Dropped commits have no report. Tell the user; a group that includes `github.sha` for pushes avoids it.
- The ELF file, linker scripts and map file still exist in the job's workspace after the build. If the job builds several targets in a row and deletes each build, have it copy each target's files to its own directory, and use those paths in the report step. `membrowse-targets.json` keeps the paths `build_cmd` produces.

If it does not fit and the user does not want it changed, use the separate workflow templates instead.

## Add the report step

Add one step per target after the build, in the same job:

```yaml
      - name: Run MemBrowse analysis
        if: ${{ !cancelled() && hashFiles('TARGET_ELF') != '' && (github.event_name == 'push' || github.event_name == 'pull_request') }}
        uses: membrowse/membrowse-action@v1
        with:
          target_name: TARGET_NAME
          elf: TARGET_ELF
          ld: TARGET_LD
          # Only the optional inputs the target uses:
          # map_file, linker_vars, partition_table, partition_name
          api_key: ${{ secrets.MEMBROWSE_API_KEY }}
          api_url: ${{ vars.MEMBROWSE_API_URL }}
          verbose: INFO
```

- The condition reports a target that was built even if another one in the job failed.
- Leave the job's own Python setup as it is; `PYTHON_VERSION` applies only to the copied templates.
- In a matrix job, take the values from the matrix so each target reports under its own `target_name`. Skip matrix entries that are not MemBrowse targets.
- Paths are relative to the workspace root, even if the job sets `working-directory`.
- Set `fetch-depth: 2` on the job's checkout step.
- An exceeded budget fails this step, and with it the project's build job. If the user does not want that, add `dont_fail_on_alerts: true`.
- Follow the repository's conventions here and in the copied templates, such as actions pinned to a commit SHA, `persist-credentials: false` or license headers.

## Add the PR comment

- **Fork PRs accepted**: copy `fork-comment.yml` and set `workflows:` to the `name:` of the existing workflow. The comment is posted only when that whole workflow finishes, which can take long if it has many jobs; tell the user.
- **No fork PRs**: copy the `comment` job from `multi-target.yml` into the existing workflow, set its `needs:` and `needs.<job>.result` to the build job, and give it `permissions: pull-requests: write`.

`.github/membrowse-targets.json` and `onboard.yml` are still needed for historical analysis.
