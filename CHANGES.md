# Changes from upstream Nord Stream

Technical delta between this fork and [synacktiv/nord-stream](https://github.com/synacktiv/nord-stream).

**Baseline:** upstream commit `06d9ae0` (2026-10-20).
**Scope:** GitHub only. The Azure DevOps and GitLab code paths are byte-identical to upstream.

Two independent sets of changes:

1. **Constant renaming** — removes the `nord-stream` string from everything pushed to the target.
2. **Timing control** — spreads the branch lifecycle over a realistic timeline instead of running every git/CI operation back to back.

---

## 1. Constant renaming

Only `nordstream/utils/constants.py` is touched. Four values:

| Constant | Upstream | This fork | Visible to the target? |
|---|---|---|---|
| `DEFAULT_BRANCH_NAME` | `dev_remote_ea5Eu/test/v1` | `dev/test/v1` | Yes — branch name, ref events |
| `GIT_USER` | `nord-stream` | `sude-live` | Yes — commit author |
| `GIT_EMAIL` | `nord-stream@localhost.com` | `sude-live@localhost.com` | Yes — commit author email |
| `DEFAULT_WORKFLOW_FILENAME` | `init_ZkITM.yaml` | `init_sude_live.yaml` | Yes — file path in the repo, workflow name in Actions |

Deliberately left at upstream values:

| Constant | Value | Why it doesn't matter |
|---|---|---|
| `OUTPUT_DIR` | `nord-stream-logs` | Local output directory on the operator's machine, never pushed |
| `USER_AGENT` | Chrome 118 on Windows | Already a generic browser UA upstream |
| `GIT_ATTACK_COMMIT_MSG` | `Test deployment` | Already generic |
| `GIT_CLEAN_COMMIT_MSG` | `Remove test deployment` | Already generic |
| `DEFAULT_PIPELINE_NAME`, `DEFAULT_REPO_NAME`, `DEFAULT_TASK_NAME` | Azure DevOps | Unused on the GitHub path |

> **Known limitation.** `GIT_USER`, `GIT_EMAIL` and `DEFAULT_WORKFLOW_FILENAME` still carry a single, unique, greppable tool name — it is just `sude-live` instead of `nord-stream`. This defeats a blocklist of the string `nord-stream`, not a defender who notices a commit author that matches no employee. For real use, override them per engagement with `--user` / `--email` (already supported upstream) and `--branch-name`, picking values that match the target's own conventions. The workflow filename has no CLI override: change the constant.

---

## 2. Timing control

### The problem

Upstream performs the whole lifecycle in one sequence with no deliberate delay:

```
git push (branch + workflow file, single commit)  ->  workflow runs  ->  delete logs  ->  delete branch
```

Two consequences, independent of any naming:

- **Branch creation and the workflow trigger are the same event.** A branch whose very first commit adds a `.github/workflows/` file is not how people work.
- **The whole lifecycle fits in seconds.** Create → run → delete inside a few seconds is a machine signature on its own.

### The change

```
git push (neutral commit)        ->  branch exists
   [wait: branch_warmup]
git push (workflow file)         ->  workflow triggered
   workflow runs (jittered polling)
   [wait: pre_cleanup]
delete run logs
   [wait: pre_delete]
delete branch
```

Off by default. Without `--pace` or any `--pace-*` option the tool behaves exactly as upstream.

### New file: `nordstream/utils/pacing.py`

`Pacing` class, class-attribute configuration in the same style as `Git`.

Four phases, `(min, max)` seconds per profile:

| Phase | Where it applies | `fast` | `normal` | `slow` |
|---|---|---|---|---|
| `branch_warmup` | branch creation → workflow commit | 20s–90s | 3m–15m | 15m–60m |
| `pre_trigger` | between two consecutive runs | 5s–20s | 10s–60s | 30s–3m |
| `pre_cleanup` | run finished → log/commit cleanup | 15s–60s | 1m–5m | 5m–15m |
| `pre_delete` | cleanup → branch deletion | 30s–3m | 10m–60m | 1h–4h |

Design points:

- **Triangular distribution**, mode at the lower third of the range (`Pacing.draw`), not uniform. Short waits are common, long ones occasional — a flat uniform spread across many runs is itself a tell.
- **API polling jitter.** `Pacing.jitter(base, ratio=0.4)` spreads the fixed 15s workflow-status poll by ±40%. Upstream polls on an exact 15s cadence, which is a pattern in the audit log regardless of naming. Returns `base` unchanged when pacing is off.
- **Range parser** (`parseRange`) accepts `300`, `30s-3m`, `5m-30m`, `1h-3h`. Bounds are swapped if given in the wrong order.
- **Interrupt semantics**, split on purpose:
  - Waits *before* a push (`branch_warmup`, `pre_trigger`) let `KeyboardInterrupt` propagate → Ctrl-C aborts the run and goes straight to cleanup.
  - Waits *during* cleanup (`pre_cleanup`, `pre_delete`) are `skippable=True` → Ctrl-C only shortens the wait. Aborting there would leave the branch and the workflow logs behind on the target.
- Sleeps in 1s slices with a "still waiting" line every 5 minutes at verbose level, so a 3h wait doesn't look like a hang.

### Modified call sites

| File | Change |
|---|---|
| `nordstream/git.py:103` | **New** `Git.gitPushWarmupCommit(branch)` — commits one file picked from `GIT_WARMUP_FILENAMES` with a message from `GIT_WARMUP_COMMIT_MSGS`, containing a random string, and pushes it. This is what creates the remote branch. |
| `nordstream/utils/constants.py` | **New** `GIT_WARMUP_FILENAMES` (`NOTES.md`, `TODO.md`, `notes.txt`, `.editorconfig`) and `GIT_WARMUP_COMMIT_MSGS` (`wip`, `initial setup`, `chore: add notes`, `wip: scaffold`, `add local notes`). Randomised per run so repeated runs don't produce identical commits. |
| `nordstream/core/github/github.py:581` | **New** `__createRemoteBranch()` — pushes the warm-up commit, then waits `branch_warmup`. No-ops when pacing is off, when `--no-warmup-commit` is set, or when the branch already exists remotely (nothing to disguise then: no branch-creation event). Raises `GitPushError` on push failure. Called from `start()` before `__createWorkflowDir()`. |
| `nordstream/core/github/github.py:377` | `__launchWorkflow()` waits `pre_trigger` before pushing, skipped for the first run of a repo (already preceded by `branch_warmup`). Tracked by the new `_workflowRunCount` counter, reset per repo. |
| `nordstream/core/github/github.py:609` | `__clean()` takes a new `paced=True` parameter. Waits `pre_cleanup` before deleting logs and `pre_delete` before `__deleteRemoteBranch()`. Both skippable. |
| `nordstream/core/github/github.py` (`start`) | `except KeyboardInterrupt` now sets `_interrupted` and logs, instead of `pass`. Cleanup is then called with `paced=False`: an operator who aborts should not have to sit through an hour of pacing before the branch is removed. |
| `nordstream/core/github/github.py` (`checkBranchProtections`) | Cleanup called with `paced=False` — read-only security check, nothing worth pacing. |
| `nordstream/cicd/github.py:537,553` | Both `waitWorkflow` poll sleeps go through `Pacing.jitter()`. The log line reports the actual delay. |
| `nordstream/commands/github.py:100` | **New** `setupPacing(args)` — parses the timing options, prints the resolved ranges, exits cleanly via `logger.critical` on a bad value. Called at the top of `start()`. |

### New CLI options

All in the `Timing:` section of `nord-stream github --help`:

| Option | Effect |
|---|---|
| `--pace <profile>` | `off` (default), `fast`, `normal`, `slow` |
| `--pace-warmup <range>` | Override `branch_warmup` |
| `--pace-trigger <range>` | Override `pre_trigger` |
| `--pace-cleanup <range>` | Override `pre_cleanup` |
| `--pace-delete <range>` | Override `pre_delete` |
| `--no-warmup-commit` | Keep upstream's single push — branch and workflow appear together |

Any `--pace-*` option enables pacing on its own; unspecified phases fall back to the `normal` profile.

### Behaviour matrix

| | Upstream | `--pace off` (default) | `--pace normal` |
|---|---|---|---|
| Pushes to create the branch | 1 (with workflow) | 1 (with workflow) | 2 (neutral, then workflow) |
| Branch create → trigger | same event | same event | 3m–15m |
| Run end → branch gone | ~seconds | ~seconds | ~11m–65m |
| Poll cadence | exactly 15s | exactly 15s | 9s–21s |
| Commits pushed (cleanup accounting) | n | n | n+1 |

---

## 3. Files changed

```
nordstream/utils/pacing.py            | new, ~200 lines
nordstream/utils/constants.py         | 4 values renamed, 2 lists added
nordstream/git.py                     | +1 method, +1 import
nordstream/core/github/github.py      | +2 attributes, +1 method, 6 call sites
nordstream/cicd/github.py             | 2 sleeps jittered, +1 import
nordstream/commands/github.py         | +6 options, +1 function, docstring
```

Not present compared to upstream: `.github/` (upstream's own CI) and `.pre-commit-config.yaml`. `pyproject.toml` is unchanged, so the package is still named `nord-stream` and the CLI entry point is still `nord-stream` — operator-side only, never visible to a target.

## 4. What is *not* addressed

Read this before relying on the fork for a detection test.

- **Log deletion is not a developer behaviour.** Pacing makes the *timing* plausible, but deleting workflow run logs through the API is an action no developer performs. It stays in the tool (upstream behaviour, `--no-clean` to skip) and remains the most detectable step. GitHub records the deletion in the organisation audit log.
- **The audit log keeps everything.** Branch create/delete and workflow events persist regardless of pacing or naming. Pacing changes how the timeline *reads*, not whether it exists.
- **The workflow YAML itself is unchanged.** The generated pipeline still echoes secrets into the job output in upstream's format. If a detection rule looks at workflow content rather than names, nothing here helps — build your own with `--build-yaml` / `--yaml`.
- **Pacing is per repo and sequential.** A full org at `--pace slow` runs for days. Use `--repo`, or `fast`, for wide passes.
- **Commit timestamps are real.** Commits are dated when they are actually made, so a run at 03:00 looks like a commit at 03:00. There is no business-hours awareness; schedule the run yourself.
- **Compiled bytecode is committed.** 14 `.pyc` files are tracked in git from before `.gitignore` was added. They are stale relative to the current source. Harmless to a target, but worth `git rm -r --cached` for repo hygiene.
