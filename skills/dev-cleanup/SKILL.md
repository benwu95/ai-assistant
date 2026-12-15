---
name: dev-cleanup
description: Remove leftover development resources — git worktrees, Docker containers, images, volumes, and build cache — while keeping everything another agent session or the user is still using. Use when finishing a task that created worktrees or Docker resources, when asked to clean up or free disk space, or when disk space runs low. Triggers: clean up, cleanup, free disk space, leftover worktrees, docker prune, 清理, 硬碟空間不足.
---

# Dev Cleanup

Use this workflow in Claude Code, Codex, or Antigravity (agy) with the host's available tools. Several agent sessions share one machine, so a resource's creator is unknown and may still be working. The bundled script decides from what it can observe at cleanup time and keeps anything it cannot show to be idle.

## Requirements

- macOS or Linux, `python3`, and `git`. Docker is optional; when the daemon is unreachable the script reports that and handles worktrees only.
- The script is `scripts/dev_cleanup.py` next to this file, installed at `~/.ai-assistant/skills/dev-cleanup/scripts/dev_cleanup.py`. The examples call it `dev_cleanup.py`.
- This skill grants no extra filesystem or Docker permissions; use the host's normal permission mechanism.

## How resources are classified

| State | Meaning | What `apply` does |
|---|---|---|
| `in-use` | A process works inside it, a running container depends on it, it is locked with `git worktree lock`, or it changed inside the quiet window (24 hours by default) | Keeps it, always |
| `review` | Nothing uses it, but removing it would lose something or its owner is unknown: uncommitted or unpushed work, a worktree outside temporary directories, a named volume, a tagged image, a container nothing identifies | Keeps it until the user approves that id |
| `removable` | Idle, and nothing unique would be lost | Removes it |

Every line of the report states the reasons behind the state. Read them instead of inferring ownership from names or paths.

## Finishing your own work

Run this before ending a task that created worktrees, containers, or images.

1. List what this session created, from your own record of the commands you ran. Worktrees are named by path, containers as `container:<name>`, images as `image:<repo>:<tag>`.
2. Leave any worktree you are about to remove, so that no shell of yours has its working directory inside it.
3. Remove exactly those resources:

   ```bash
   python3 dev_cleanup.py apply --mine /path/to/worktree --mine container:my-test-db --mine image:my-app:test
   ```

   `--mine` limits the run to the named ids and skips the checks that only express unknown ownership (the quiet window, the unknown creator). Every other check still applies.
4. Read the output. `removed` lines are done. A `kept` line names a resource that is in use or holds unsaved work; report it to the user with the stated reason and leave it in place.

Name only resources you know this session created. When that record is incomplete, for example after the conversation was summarized, use the sweep below instead of guessing.

## Sweeping the machine

Use this when the user asks to clean up or free disk space.

1. Scan. This step is read-only.

   ```bash
   python3 dev_cleanup.py scan
   ```

   Worktrees are found in git repositories at each `--root` directory and directly under it; the default root is the parent directory of the current repository. Pass `--root` once per directory to cover other locations.
2. Show the user the `REMOVABLE` and `REVIEW` sections with sizes and reasons, and ask which to remove. A default selection, a timeout, or no reply is not consent.
3. Remove what was approved:

   ```bash
   python3 dev_cleanup.py apply                              # every removable resource
   python3 dev_cleanup.py apply --only buildcache            # a subset of the removable ones
   python3 dev_cleanup.py apply --approve volume:app_pgdata  # plus a review item the user named
   ```

   `--approve` takes ids the user explicitly named after seeing their reasons. An approved worktree with uncommitted files is removed together with those files.
4. Report what was removed, what was kept and why, and what still needs a decision.

## Rules

- Remove resources through `dev_cleanup.py apply`. It re-checks each resource immediately before removing it and relies on the native commands' own refusals as the last guard, which a manual `--force` or a blanket prune bypasses.
- Treat `in-use` as final for the current run. When the user wants such a resource gone, they stop whatever is using it and run the cleanup again.
- Keep the quiet window at its default unless the user asks for a different one with `--window HOURS`.
- Pass `--skip worktrees` or `--skip docker` to leave one family out.
- One `apply` runs at a time per user; when another is running, wait for it and retry.
