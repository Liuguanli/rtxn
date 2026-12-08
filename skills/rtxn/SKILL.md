---
name: rtxn
description: Inspect rtxn metadata database size and contents, run garbage collection (GC + VACUUM), or manage paused/resumed session transactions when the user asks about rtxn status, DB size, conflict tracking, or GC.
---

# Managing `rtxn` in GitHub Copilot CLI

Use the `rtxn` command (or `python3 -m rtxn` from the installed plugin root) to inspect or compact the repository's `.git/rtxn/txn.db` metadata store:

1. **Inspect database size, table counts, active/paused sessions, and pinned notes:**
   ```bash
   rtxn status
   # or JSON output:
   rtxn status --json
   ```

2. **Garbage-collect finished transactions and shrink SQLite on disk (`VACUUM`):**
   ```bash
   # Preview reclaimable rows without deleting:
   rtxn gc --dry-run

   # Reclaim finished (COMMITTED/ABORTED) rows while keeping PAUSED & NOTE rows resumable:
   rtxn gc

   # Also retire old PAUSED sessions and reclaim their rows:
   rtxn gc --include-paused
   ```

3. **Pause, resume, or finish sessions manually:**
   ```bash
   rtxn pause --all
   rtxn resume --session <SESSION_ID>
   rtxn finish --all   # marks sessions COMMITTED so `rtxn gc` can reclaim them
   ```
