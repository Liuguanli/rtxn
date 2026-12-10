-------------------------- MODULE AgentConcurrency --------------------------
(***************************************************************************)
(* Formal TLA+ model comparing:                                            *)
(*   1. Baseline ("git"): Git worktree + three-way merge workflow          *)
(*   2. Proposed ("rtxn"): MVCC + OCC + Notification + Repair + 2PC CAS    *)
(*                                                                         *)
(* Scope boundary:                                                         *)
(*   This specification verifies file-version and read-dependency          *)
(*   consistency across concurrent agent transactions (SnapshotConsistency,*)
(*   CommitConsistency, ConflictDetection, and 2PC NotificationIntegrity), *)
(*   not the semantic correctness of agent-generated prose or code.        *)
(***************************************************************************)

EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS
    Agents,         \* Set of concurrent agents, e.g. {A1, A2}
    Files,          \* Set of repository files, e.g. {FA, FB}
    NoAgent,        \* Sentinel value outside Agents
    MaxCommits,     \* Upper bound on published commits, e.g. 3 (versions 1..4)
    Mode,           \* "git" (Baseline) or "rtxn" (Proposed)
    EnableCrash     \* BOOLEAN: enable mid-2PC crashes and recovery in "rtxn"

ASSUME Mode \in {"git", "rtxn"}
ASSUME NoAgent \notin Agents
ASSUME MaxCommits \in Nat /\ MaxCommits >= 1
ASSUME EnableCrash \in BOOLEAN

Versions == 1..(MaxCommits + 1)
OptVersions == 0..(MaxCommits + 1)
AgentStates == {"IDLE", "ACTIVE", "VALIDATED", "REPAIR", "COMMITTED", "ABORTED"}
IntentPhases == {"NONE", "PREPARED", "CAS_DONE"}

VARIABLES
    mainSnap,               \* [Files -> Versions]: committed versions on main
    commitSeq,              \* 0..MaxCommits: number of commits on main
    snapHistory,            \* Seq([Files -> Versions]): history S_0, S_1, ...
    state,                  \* [Agents -> AgentStates]
    wsSnap,                 \* [Agents -> [Files -> Versions]]: worktree snapshot
    viewReads,              \* [Agents -> [Files -> OptVersions]]: versions read in current view
    readSet,                \* [Agents -> [Files -> OptVersions]]: DB-recorded read_set ("rtxn" only)
    writeBase,              \* [Agents -> [Files -> OptVersions]]: base version of modified files
    trueDeps,               \* [Agents -> [Files -> OptVersions]]: ground-truth read deps of edits
    staleEdit,              \* [Agents -> BOOLEAN]: uncommitted edit awaits re-read + repair
    refreshed,              \* [Agents -> BOOLEAN]: agent refreshed worktree after latest notice
    notifPending,           \* SUBSET (Agents \X Files): queued asynchronous notifications
    notifOwed,              \* SUBSET (Agents \X Files): readers invalidated by in-flight 2PC
    notifiedSinceRefresh,   \* SUBSET (Agents \X Files): readers notified since their last refresh
    intent,                 \* [phase: IntentPhases, agent: Agents \cup {NoAgent}, newSnap: [Files -> Versions]]
    crashed,                \* BOOLEAN: coordinator crashed mid-publication
    staleCommitHappened     \* BOOLEAN: latch set iff a commit lands with stale read/write deps

vars == <<
    mainSnap, commitSeq, snapHistory, state, wsSnap, viewReads, readSet,
    writeBase, trueDeps, staleEdit, refreshed, notifPending, notifOwed,
    notifiedSinceRefresh, intent, crashed, staleCommitHappened
>>

InitSnap == [f \in Files |-> 1]
ZeroMap  == [f \in Files |-> 0]
NoIntent == [phase |-> "NONE", agent |-> NoAgent, newSnap |-> InitSnap]

-----------------------------------------------------------------------------
(* Helper predicates *)

HasWrites(a) == \E f \in Files : writeBase[a][f] /= 0

WriteBasesMatchMain(a) ==
    \A f \in Files : writeBase[a][f] = 0 \/ writeBase[a][f] = mainSnap[f]

ReadSetMatchesMain(a) ==
    \A f \in Files : readSet[a][f] = 0 \/ readSet[a][f] = mainSnap[f]

HasUndeliveredNotif(a) ==
    \E f \in Files : <<a, f>> \in notifPending

\* Admission predicate at the commit gate for each mode
GateAdmits(a) ==
    IF Mode = "git"
    THEN WriteBasesMatchMain(a)
    ELSE /\ intent.phase = "NONE"
         /\ ~crashed
         /\ ~staleEdit[a]
         /\ ~HasUndeliveredNotif(a)
         /\ ReadSetMatchesMain(a)
         /\ WriteBasesMatchMain(a)

\* Ground-truth check whether agent a's staged edits depend on an outdated file version
HasGroundTruthStaleDep(a) ==
    \E f \in Files :
        \/ (trueDeps[a][f] /= 0 /\ trueDeps[a][f] /= mainSnap[f])
        \/ (writeBase[a][f] /= 0 /\ writeBase[a][f] /= mainSnap[f])

-----------------------------------------------------------------------------
(* Initial state: File A v1, File B v1 *)

Init ==
    /\ mainSnap = InitSnap
    /\ commitSeq = 0
    /\ snapHistory = <<InitSnap>>
    /\ state = [a \in Agents |-> "IDLE"]
    /\ wsSnap = [a \in Agents |-> InitSnap]
    /\ viewReads = [a \in Agents |-> ZeroMap]
    /\ readSet = [a \in Agents |-> ZeroMap]
    /\ writeBase = [a \in Agents |-> ZeroMap]
    /\ trueDeps = [a \in Agents |-> ZeroMap]
    /\ staleEdit = [a \in Agents |-> FALSE]
    /\ refreshed = [a \in Agents |-> FALSE]
    /\ notifPending = {}
    /\ notifOwed = {}
    /\ notifiedSinceRefresh = {}
    /\ intent = NoIntent
    /\ crashed = FALSE
    /\ staleCommitHappened = FALSE

-----------------------------------------------------------------------------
(* Agent workspace actions *)

\* Agent opens an isolated worktree at a settled main snapshot
Begin(a) ==
    /\ state[a] = "IDLE"
    /\ commitSeq < MaxCommits
    /\ intent.phase = "NONE"
    /\ ~crashed
    /\ state' = [state EXCEPT ![a] = "ACTIVE"]
    /\ wsSnap' = [wsSnap EXCEPT ![a] = mainSnap]
    /\ viewReads' = [viewReads EXCEPT ![a] = ZeroMap]
    /\ readSet' = [readSet EXCEPT ![a] = ZeroMap]
    /\ writeBase' = [writeBase EXCEPT ![a] = ZeroMap]
    /\ trueDeps' = [trueDeps EXCEPT ![a] = ZeroMap]
    /\ staleEdit' = [staleEdit EXCEPT ![a] = FALSE]
    /\ refreshed' = [refreshed EXCEPT ![a] = FALSE]
    /\ UNCHANGED <<
        mainSnap, commitSeq, snapHistory, notifPending, notifOwed,
        notifiedSinceRefresh, intent, crashed, staleCommitHappened
       >>

\* Agent reads file f from its logical worktree snapshot
ReadFile(a, f) ==
    /\ state[a] \in {"ACTIVE", "REPAIR"}
    /\ viewReads[a][f] = 0
    /\ LET v == wsSnap[a][f] IN
       /\ viewReads' = [viewReads EXCEPT ![a][f] = v]
       /\ readSet' = IF Mode = "rtxn"
                     THEN [readSet EXCEPT ![a][f] = v]
                     ELSE readSet
    /\ UNCHANGED <<
        mainSnap, commitSeq, snapHistory, state, wsSnap, writeBase, trueDeps,
        staleEdit, refreshed, notifPending, notifOwed, notifiedSinceRefresh,
        intent, crashed, staleCommitHappened
       >>

\* Agent modifies file f based on the files it has read so far
WriteFile(a, f) ==
    /\ state[a] = "ACTIVE"
    /\ writeBase[a][f] = 0
    /\ writeBase' = [writeBase EXCEPT ![a][f] = wsSnap[a][f]]
    /\ trueDeps' = [trueDeps EXCEPT ![a] =
        [g \in Files |-> IF viewReads[a][g] /= 0 THEN viewReads[a][g] ELSE trueDeps[a][g]]]
    /\ UNCHANGED <<
        mainSnap, commitSeq, snapHistory, state, wsSnap, viewReads, readSet,
        staleEdit, refreshed, notifPending, notifOwed, notifiedSinceRefresh,
        intent, crashed, staleCommitHappened
       >>

-----------------------------------------------------------------------------
(* Validation, asynchronous notification, refresh, and repair *)

\* Lock-free pre-check before acquiring the commit gate (another commit can race after this!)
ValidateLockFree(a) ==
    /\ state[a] = "ACTIVE"
    /\ HasWrites(a)
    /\ IF Mode = "git"
       THEN WriteBasesMatchMain(a)
       ELSE /\ ~staleEdit[a]
            /\ ReadSetMatchesMain(a)
            /\ WriteBasesMatchMain(a)
    /\ state' = [state EXCEPT ![a] = "VALIDATED"]
    /\ UNCHANGED <<
        mainSnap, commitSeq, snapHistory, wsSnap, viewReads, readSet,
        writeBase, trueDeps, staleEdit, refreshed, notifPending, notifOwed,
        notifiedSinceRefresh, intent, crashed, staleCommitHappened
       >>

\* Asynchronous (possibly delayed) delivery of a queued invalidation diff
DeliverNotification(a, f) ==
    /\ Mode = "rtxn"
    /\ <<a, f>> \in notifPending
    /\ state[a] \in {"ACTIVE", "VALIDATED", "REPAIR"}
    /\ notifPending' = notifPending \ {<<a, f>>}
    /\ state' = [state EXCEPT ![a] = "REPAIR"]
    /\ refreshed' = [refreshed EXCEPT ![a] = FALSE]
    /\ UNCHANGED <<
        mainSnap, commitSeq, snapHistory, wsSnap, viewReads, readSet,
        writeBase, trueDeps, staleEdit, notifOwed, notifiedSinceRefresh,
        intent, crashed, staleCommitHappened
       >>

\* Backward-validation gate blocks a stale commit even if notifications have not arrived yet
RejectStaleAtGate(a) ==
    /\ Mode = "rtxn"
    /\ intent.phase = "NONE"
    /\ ~crashed
    /\ state[a] \in {"ACTIVE", "VALIDATED"}
    /\ HasWrites(a)
    /\ ~GateAdmits(a)
    /\ state' = [state EXCEPT ![a] = "REPAIR"]
    /\ refreshed' = [refreshed EXCEPT ![a] = FALSE]
    /\ notifPending' = notifPending \ {<<a, f>> : f \in Files}
    /\ UNCHANGED <<
        mainSnap, commitSeq, snapHistory, wsSnap, viewReads, readSet,
        writeBase, trueDeps, staleEdit, notifOwed, notifiedSinceRefresh,
        intent, crashed, staleCommitHappened
       >>

\* Agent refreshes its worktree to current main; changed reads must be re-read & edits repaired
RefreshSnapshot(a) ==
    /\ Mode = "rtxn"
    /\ intent.phase = "NONE"
    /\ ~crashed
    /\ state[a] = "REPAIR"
    /\ wsSnap[a] /= mainSnap
    /\ WriteBasesMatchMain(a)
    /\ LET depChanged == \E f \in Files : trueDeps[a][f] /= 0 /\ trueDeps[a][f] /= mainSnap[f]
           keptReads  == [f \in Files |->
                            IF viewReads[a][f] /= 0 /\ viewReads[a][f] = mainSnap[f]
                            THEN mainSnap[f]
                            ELSE 0]
       IN
       /\ wsSnap' = [wsSnap EXCEPT ![a] = mainSnap]
       /\ viewReads' = [viewReads EXCEPT ![a] = keptReads]
       /\ readSet' = [readSet EXCEPT ![a] = keptReads]
       /\ staleEdit' = [staleEdit EXCEPT ![a] = (staleEdit[a] \/ depChanged)]
       /\ refreshed' = [refreshed EXCEPT ![a] = TRUE]
       /\ notifPending' = notifPending \ {<<a, f>> : f \in Files}
       /\ notifiedSinceRefresh' = notifiedSinceRefresh \ {<<a, f>> : f \in Files}
    /\ UNCHANGED <<
        mainSnap, commitSeq, snapHistory, state, writeBase, trueDeps,
        notifOwed, intent, crashed, staleCommitHappened
       >>

\* After refreshing and re-reading every changed dependency, agent repairs its edits
RepairWrite(a) ==
    /\ Mode = "rtxn"
    /\ state[a] = "REPAIR"
    /\ refreshed[a]
    /\ HasWrites(a)
    /\ \A g \in Files : trueDeps[a][g] /= 0 => viewReads[a][g] = wsSnap[a][g]
    /\ \A g \in Files : writeBase[a][g] /= 0 => writeBase[a][g] = wsSnap[a][g]
    /\ trueDeps' = [trueDeps EXCEPT ![a] = viewReads[a]]
    /\ staleEdit' = [staleEdit EXCEPT ![a] = FALSE]
    /\ refreshed' = [refreshed EXCEPT ![a] = FALSE]
    /\ state' = [state EXCEPT ![a] = "ACTIVE"]
    /\ UNCHANGED <<
        mainSnap, commitSeq, snapHistory, wsSnap, viewReads, readSet,
        writeBase, notifPending, notifOwed, notifiedSinceRefresh,
        intent, crashed, staleCommitHappened
       >>

\* Fallback abort & clean restart on current main (e.g., on write-write conflict)
AbortRestart(a) ==
    /\ Mode = "rtxn"
    /\ intent.phase = "NONE"
    /\ ~crashed
    /\ state[a] = "REPAIR"
    /\ state' = [state EXCEPT ![a] = "ACTIVE"]
    /\ wsSnap' = [wsSnap EXCEPT ![a] = mainSnap]
    /\ viewReads' = [viewReads EXCEPT ![a] = ZeroMap]
    /\ readSet' = [readSet EXCEPT ![a] = ZeroMap]
    /\ writeBase' = [writeBase EXCEPT ![a] = ZeroMap]
    /\ trueDeps' = [trueDeps EXCEPT ![a] = ZeroMap]
    /\ staleEdit' = [staleEdit EXCEPT ![a] = FALSE]
    /\ refreshed' = [refreshed EXCEPT ![a] = FALSE]
    /\ notifPending' = notifPending \ {<<a, f>> : f \in Files}
    /\ notifiedSinceRefresh' = notifiedSinceRefresh \ {<<a, f>> : f \in Files}
    /\ UNCHANGED <<
        mainSnap, commitSeq, snapHistory, notifOwed,
        intent, crashed, staleCommitHappened
       >>

-----------------------------------------------------------------------------
(* Publication actions: Baseline Git vs. Proposed Split-State 2PC *)

\* Baseline Git: 3-way merge checks only modified files, ignoring read dependencies
GitMergeCommit(a) ==
    /\ Mode = "git"
    /\ commitSeq < MaxCommits
    /\ state[a] \in {"ACTIVE", "VALIDATED"}
    /\ HasWrites(a)
    /\ WriteBasesMatchMain(a)
    /\ LET newVer   == commitSeq + 2
           nextSnap == [f \in Files |-> IF writeBase[a][f] /= 0 THEN newVer ELSE mainSnap[f]]
           badDep   == HasGroundTruthStaleDep(a)
       IN
       /\ staleCommitHappened' = (staleCommitHappened \/ badDep)
       /\ mainSnap' = nextSnap
       /\ commitSeq' = commitSeq + 1
       /\ snapHistory' = Append(snapHistory, nextSnap)
       /\ state' = [state EXCEPT ![a] = "COMMITTED"]
    /\ UNCHANGED <<
        wsSnap, viewReads, readSet, writeBase, trueDeps, staleEdit, refreshed,
        notifPending, notifOwed, notifiedSinceRefresh, intent, crashed
       >>

\* Baseline Git: 3-way merge aborts when another agent already modified the same file
GitMergeConflictAbort(a) ==
    /\ Mode = "git"
    /\ state[a] \in {"ACTIVE", "VALIDATED"}
    /\ HasWrites(a)
    /\ ~WriteBasesMatchMain(a)
    /\ state' = [state EXCEPT ![a] = "ABORTED"]
    /\ UNCHANGED <<
        mainSnap, commitSeq, snapHistory, wsSnap, viewReads, readSet,
        writeBase, trueDeps, staleEdit, refreshed, notifPending, notifOwed,
        notifiedSinceRefresh, intent, crashed, staleCommitHappened
       >>

\* Proposed Step 1: Coordinator re-verifies read/write sets and writes durable VALIDATED intent
PrepareIntent(a) ==
    /\ Mode = "rtxn"
    /\ commitSeq < MaxCommits
    /\ state[a] = "VALIDATED"
    /\ GateAdmits(a)
    /\ LET newVer   == commitSeq + 2
           nextSnap == [f \in Files |-> IF writeBase[a][f] /= 0 THEN newVer ELSE mainSnap[f]]
           owed     == {<<b, f>> \in Agents \X Files :
                            /\ b /= a
                            /\ state[b] \in {"ACTIVE", "VALIDATED", "REPAIR"}
                            /\ readSet[b][f] /= 0
                            /\ readSet[b][f] /= nextSnap[f]}
       IN
       /\ intent' = [phase |-> "PREPARED", agent |-> a, newSnap |-> nextSnap]
       /\ notifOwed' = owed
    /\ UNCHANGED <<
        mainSnap, commitSeq, snapHistory, state, wsSnap, viewReads, readSet,
        writeBase, trueDeps, staleEdit, refreshed, notifPending, notifiedSinceRefresh,
        crashed, staleCommitHappened
       >>

\* Proposed Step 2: Hook-guarded atomic compare-and-swap advances main
ExecuteRefCAS ==
    /\ Mode = "rtxn"
    /\ ~crashed
    /\ intent.phase = "PREPARED"
    /\ LET a      == intent.agent
           badDep == HasGroundTruthStaleDep(a)
       IN
       /\ staleCommitHappened' = (staleCommitHappened \/ badDep)
       /\ mainSnap' = intent.newSnap
       /\ commitSeq' = commitSeq + 1
       /\ snapHistory' = Append(snapHistory, intent.newSnap)
       /\ intent' = [intent EXCEPT !.phase = "CAS_DONE"]
    /\ UNCHANGED <<
        state, wsSnap, viewReads, readSet, writeBase, trueDeps, staleEdit, refreshed,
        notifPending, notifOwed, notifiedSinceRefresh, crashed
       >>

\* Proposed Step 3: Finalize intent and enqueue notifications in metadata DB
FinalizePublish ==
    /\ Mode = "rtxn"
    /\ ~crashed
    /\ intent.phase = "CAS_DONE"
    /\ LET a == intent.agent IN
       /\ state' = [state EXCEPT ![a] = "COMMITTED"]
       /\ notifPending' = (notifPending \ {<<a, f>> : f \in Files}) \cup notifOwed
       /\ notifiedSinceRefresh' = (notifiedSinceRefresh \ {<<a, f>> : f \in Files}) \cup notifOwed
       /\ notifOwed' = {}
       /\ intent' = NoIntent
    /\ UNCHANGED <<
        mainSnap, commitSeq, snapHistory, wsSnap, viewReads, readSet,
        writeBase, trueDeps, staleEdit, refreshed, crashed, staleCommitHappened
       >>

\* Optional fault injection: coordinator crashes mid-2PC (before or after RefCAS)
CoordinatorCrash ==
    /\ Mode = "rtxn"
    /\ EnableCrash
    /\ ~crashed
    /\ intent.phase \in {"PREPARED", "CAS_DONE"}
    /\ crashed' = TRUE
    /\ UNCHANGED <<
        mainSnap, commitSeq, snapHistory, state, wsSnap, viewReads, readSet,
        writeBase, trueDeps, staleEdit, refreshed, notifPending, notifOwed,
        notifiedSinceRefresh, intent, staleCommitHappened
       >>

\* Idempotent crash recovery: abort unapplied intent, or roll forward post-CAS notifications
CoordinatorRecover ==
    /\ Mode = "rtxn"
    /\ crashed
    /\ IF intent.phase = "PREPARED"
       THEN /\ state' = [state EXCEPT ![intent.agent] = "ACTIVE"]
            /\ intent' = NoIntent
            /\ notifOwed' = {}
            /\ UNCHANGED <<notifPending, notifiedSinceRefresh>>
       ELSE /\ state' = [state EXCEPT ![intent.agent] = "COMMITTED"]
            /\ notifPending' = (notifPending \ {<<intent.agent, f>> : f \in Files}) \cup notifOwed
            /\ notifiedSinceRefresh' =
                (notifiedSinceRefresh \ {<<intent.agent, f>> : f \in Files}) \cup notifOwed
            /\ notifOwed' = {}
            /\ intent' = NoIntent
    /\ crashed' = FALSE
    /\ UNCHANGED <<
        mainSnap, commitSeq, snapHistory, wsSnap, viewReads, readSet,
        writeBase, trueDeps, staleEdit, refreshed, staleCommitHappened
       >>

\* Allow stuttering once commit budget is reached or all agents have terminated/idled
Terminated ==
    /\ intent.phase = "NONE"
    /\ ~crashed
    /\ (commitSeq = MaxCommits \/ \A a \in Agents : state[a] \in {"COMMITTED", "ABORTED"})
    /\ UNCHANGED vars

-----------------------------------------------------------------------------
(* Next-state relation *)

Next ==
    \/ \E a \in Agents :
        \/ Begin(a)
        \/ ValidateLockFree(a)
        \/ RejectStaleAtGate(a)
        \/ RefreshSnapshot(a)
        \/ RepairWrite(a)
        \/ AbortRestart(a)
        \/ GitMergeCommit(a)
        \/ GitMergeConflictAbort(a)
        \/ PrepareIntent(a)
    \/ \E a \in Agents, f \in Files :
        \/ ReadFile(a, f)
        \/ WriteFile(a, f)
        \/ DeliverNotification(a, f)
    \/ ExecuteRefCAS
    \/ FinalizePublish
    \/ CoordinatorCrash
    \/ CoordinatorRecover
    \/ Terminated

Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
(* Core safety invariants *)

TypeOK ==
    /\ mainSnap \in [Files -> Versions]
    /\ commitSeq \in 0..MaxCommits
    /\ state \in [Agents -> AgentStates]
    /\ wsSnap \in [Agents -> [Files -> Versions]]
    /\ viewReads \in [Agents -> [Files -> OptVersions]]
    /\ readSet \in [Agents -> [Files -> OptVersions]]
    /\ writeBase \in [Agents -> [Files -> OptVersions]]
    /\ trueDeps \in [Agents -> [Files -> OptVersions]]
    /\ staleEdit \in [Agents -> BOOLEAN]
    /\ refreshed \in [Agents -> BOOLEAN]
    /\ notifPending \subseteq (Agents \X Files)
    /\ notifOwed \subseteq (Agents \X Files)
    /\ notifiedSinceRefresh \subseteq (Agents \X Files)
    /\ intent.phase \in IntentPhases
    /\ intent.agent \in (Agents \cup {NoAgent})
    /\ intent.newSnap \in [Files -> Versions]
    /\ crashed \in BOOLEAN
    /\ staleCommitHappened \in BOOLEAN

\* Property 1 (Snapshot Consistency):
\* Every file read in an agent's active view comes from a single committed logical snapshot.
SnapshotConsistency ==
    \A a \in Agents :
        state[a] \in {"ACTIVE", "VALIDATED", "REPAIR"} =>
            /\ \E i \in 1..Len(snapHistory) : wsSnap[a] = snapHistory[i]
            /\ \A f \in Files :
                viewReads[a][f] /= 0 => viewReads[a][f] = wsSnap[a][f]

\* Property 2 (Commit Consistency):
\* No agent ever commits modifications that depend on an outdated file version or stale base.
CommitConsistency ==
    ~staleCommitHappened

\* Protocol-recognized conflict on file f for agent a
ProtocolDetectsConflict(a, f) ==
    IF Mode = "git"
    THEN writeBase[a][f] /= 0 /\ writeBase[a][f] /= mainSnap[f]
    ELSE /\ (readSet[a][f] /= 0 /\ readSet[a][f] /= mainSnap[f])
            \/ (writeBase[a][f] /= 0 /\ writeBase[a][f] /= mainSnap[f])
            \/ staleEdit[a]
         /\ ~GateAdmits(a)

\* Property 3 (Conflict Detection):
\* Whenever a settled commit invalidates an active agent's read dependency, the system
\* detects the conflict and blocks stale publication.
ConflictDetection ==
    (intent.phase = "NONE" /\ ~crashed) =>
        \A a \in Agents, f \in Files :
            /\ state[a] \in {"ACTIVE", "VALIDATED", "REPAIR"}
            /\ ( (viewReads[a][f] /= 0 /\ viewReads[a][f] /= mainSnap[f])
                 \/ (trueDeps[a][f] /= 0 /\ trueDeps[a][f] /= mainSnap[f]) )
            => ProtocolDetectsConflict(a, f)

\* Split-State 2PC Recovery Invariant:
\* Once any publication settles (including after crash recovery), no owed notification is lost.
NotificationIntegrity ==
    (Mode = "rtxn" /\ intent.phase = "NONE" /\ ~crashed) =>
        /\ notifOwed = {}
        /\ \A a \in Agents, f \in Files :
            (state[a] \in {"ACTIVE", "VALIDATED"} /\ <<a, f>> \in notifiedSinceRefresh)
                => <<a, f>> \in notifPending

AgentFileSymmetry == Permutations(Agents) \cup Permutations(Files)

=============================================================================
