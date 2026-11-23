# Superseded runs of `pilot.cooper` (first gate message format)

In these runs the gate's and the CI's rejection named only the failing hidden tests,
with pytest's one-line message (`FAILED tests/...::test_x - assert 1 == 0`).

* `claude-haiku-4.5/reactive-r1` (complete run): B published first. A was notified of B's change to
  `src/click/core.py`, and the gate then rejected A four times for feature 2's hidden test
  `test_shell_completion_resolve_context_with_on_exit` (`assert 1 == 0`). A searched the
  repository for the hidden test, read the assertion as "the callback must run once"
  (the test requires that it never runs during completion), and reached the session's
  30-credit limit (exit 1). Main kept B's correct feature 2; feature 1 was never
  published.
* `claude-haiku-4.5/ctr-r1-stopped`: stopped by hand after about 2.5 minutes, when the format was
  changed; only the two sessions' usage (28.2 credits) and events are kept.

From the next runs on, a failed check also shows pytest's short traceback of each
failing test (`--tb=short`: the failing line of the test and the assertion's values),
as a CI log does. `baseline-r1` in `logs/cooper/claude-haiku-4.5/` is unaffected: both of its CI checks
passed on the first attempt, so its agents never saw a rejection.

## Runs with the CI-style message but a 30-credit limit per session

* `claude-haiku-4.5/reactive-r1-cap30` (complete run): B published first; A was notified of B's change to
  `src/click/core.py` after its 18th tool call and finished its own change. The gate then
  rejected A for `test_shell_completion_resolve_context_with_on_exit`; with the traceback,
  A stated the cause correctly ("the test expects that the `on_exit` callback is NOT called
  during resolution ... I need to only close intermediate contexts"), but it had spent its
  30 credits (30.2, exit 1) and made no further tool call. Main kept B's correct feature 2;
  feature 1 was never published.
* `claude-haiku-4.5/ctr-r1-cap30` (complete run): A published first (12.9 credits). B's first stop was
  held back as STALE (A had changed `src/click/shell_completion.py`, which B had read);
  B repaired, and the gate then rejected B six times for its own hidden test
  `test_shell_completion_resolve_context_with_on_exit`, which A's closing of completion
  contexts now made fail. B had spent its 30 credits (30.3) and made no tool call after
  its second rejection. Main kept A's correct feature 1; feature 2 was never published.

From the next runs on, each session may spend 60 credits (`--max-credits 60`). Runs in
`logs/cooper/claude-haiku-4.5/` in which no session reached 30 credits are unaffected by the change.

## Gemini 4 Carbon: a 30-minute limit per run

* `gemini-4-carbon/reactive-r1-timeout30` (stopped by the run's time limit): A published
  feature 1 after 12 minutes (68.2 credits). The gate rejected B twice for
  `test_shell_completion_resolve_context_with_on_exit`; B was still repairing, after
  several minutes of reasoning per request, when the run's 30-minute limit stopped it
  (exit 143, 168.6 credits). Main kept A's feature 1; feature 2 was never published.

From the next Gemini runs on, a run may take two hours and a session may spend 450
credits (`MODELS` in `pilot/cooper.py`). The other models' runs took at most about ten
minutes, so the 30-minute limit never bound them.

## STORM: CI on the shared workspace with the agent's own task only

* `claude-opus-5.5/storm-r1-own-task-ci` (complete run, 45.7 credits): B changed only
  `src/click/core.py` (five edits through STORM's editor) and its CI passed (76/76). A
  then changed `src/click/shell_completion.py` and its CI, which ran only feature 1's
  tests, passed (68/68). The agents never edited the same file, so STORM's Manager
  rejected no write, and no check ran feature 2's tests after A's change: main failed
  `test_shell_completion_resolve_context_with_on_exit` (`assert 1 == 0`).

From the next runs on, STORM's CI (`pilot.ci_hook --regress`) also runs the tests of
every task whose check passed before, one check at a time, as the merge queue runs
those of every task already merged and rtxn's gate those of every task already
published.
