---
name: rtxn-shared-repo
description: Use for every change to the shared repository managed by rtxn. Explains how to inspect, change, and publish code through the rtxn transaction tools, and how to react to notifications and to STALE, REJECTED, ABORTED, or CONFLICT commit results.
allowed-tools: mcp__rtxn__*
---

# Changing the shared repository through rtxn

Other agents change this repository while you work. The `rtxn` tools are the
only way to publish a change: every commit is checked against the versions you
observed and validated with protected tests before it reaches `main`.

1. Call `begin` once per task. It reports a private workspace, which is a view
   for running code; editing files there publishes nothing.
2. Inspect code with `read` and `search`. They record the versions you
   observed, so you are notified when another agent changes them. Code you
   inspect any other way (shell commands, running scripts) is not tracked and
   is only checked when you commit.
3. Change code with `write` or `edit`. Changes stay tentative until `commit`.
4. When a tool result ends with `[rtxn] N pending notification(s)`, or `commit`
   returns `STALE`: call `notifications` to see what changed (with diffs), then
   `refresh`. Keep the work the change does not affect, repair what it does
   affect, and `commit` again. Do not restart the whole task.
5. When `commit` returns `REJECTED`, read the failing test and fix the code.
   Tests are protected: do not modify, skip, or special-case them.
6. When `commit` returns `ABORTED`, call `begin` and redo the task. When it
   returns `CONFLICT`, remove the conflict markers with `edit`, then `commit`.
   When it returns `PAUSED`, publication waits for an operator recovery: keep
   your work and `commit` again later.
7. Call `status` to see your transaction, its snapshot, and your tentative
   writes. Call `abort` only to abandon the task; nothing is published.

Never push, update Git refs, or write under `tests/`. Such attempts are
rejected and logged.
