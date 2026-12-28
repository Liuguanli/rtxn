-------------------------- MODULE AgentConcurrency --------------------------
(***************************************************************************)
(* Unified TLA+ model of file access and publication:                     *)
(*   - "files":         Plain shared files; writes visible immediately    *)
(*   - "git":           Git worktrees + 3-way merge                        *)
(*   - "mq":            Merge queue (serialized rebase + task merge)       *)
(*   - "storm":         Shared workspace + write-only check, no gate       *)
(*   - "claim":         Upfront file-write claims, blind ref update        *)
(*   - "coagent":       Shared streaming state + launch-order repair       *)
(*   - "coagent_wt":    Worktrees + predetermined launch serialization     *)
(*   - "occ":           MVCC + OCC backward validation + abort/restart     *)
(*   - "ctr":           MVCC + OCC + commit-time repair (no live notify)   *)
(*   - "rtxn_nointent": rtxn ablation without durable pre-CAS 2PC intent   *)
(*   - "rtxn":          Proposed MVCC + OCC + Notify + Repair + 2PC CAS    *)
(*                                                                         *)
(* Scope boundary:                                                         *)
(*   Verifies file-version and read-dependency consistency across          *)
(*   concurrent agent transactions, not LLM-generated prose semantics.     *)
(***************************************************************************)

EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS
    Agents,                 \* Set of concurrent agents, e.g. {A1, A2}
    Files,                  \* Set of repository files, e.g. {FA, FB}
    NoAgent,                \* Sentinel value outside Agents
    MaxCommits,             \* Upper bound on published commits, e.g. 3 (versions 1..4)
    Mode,                   \* One of AllModes below
    EnableCrash,            \* BOOLEAN: enable mid-2PC crashes and recovery
    TestCoversStaleDep,     \* BOOLEAN: whether combined gate tests catch stale derivations
    AllowUncooperativeC2    \* BOOLEAN: model gateway.py refresh() when agent ignores diff (R5b)

AllModes == {
    "files", "git", "mq", "storm", "claim", "coagent", "coagent_wt",
    "occ", "ctr", "rtxn_nointent", "rtxn"
}
SharedModes == {"files", "storm", "coagent"}
ReadTrackedModes == {"storm", "coagent", "coagent_wt", "occ", "ctr", "rtxn_nointent", "rtxn"}
TwoPCModes == {"occ", "ctr", "rtxn_nointent", "rtxn"}
TestGatedModes == {"mq", "occ", "ctr", "rtxn_nointent", "rtxn"}
LiveNotifyModes == {"rtxn_nointent", "rtxn"}
RepairModes == {"coagent_wt", "ctr", "rtxn_nointent", "rtxn"}

ASSUME Mode \in AllModes
ASSUME NoAgent \notin Agents
ASSUME MaxCommits \in Nat /\ MaxCommits >= 1
ASSUME EnableCrash \in BOOLEAN
ASSUME TestCoversStaleDep \in BOOLEAN
ASSUME AllowUncooperativeC2 \in BOOLEAN

DirtyVer == MaxCommits + 2
Versions == 1..(MaxCommits + 1)
SharedVersions == 1..DirtyVer
OptVersions == 0..DirtyVer
Ranks == 0..Cardinality(Agents)
AgentStates == {"IDLE", "ACTIVE", "VALIDATED", "REPAIR", "COMMITTED", "ABORTED"}
IntentPhases == {"NONE", "PREPARED", "CAS_DONE"}

VARIABLES
    mainSnap,               \* [Files -> Versions]: committed versions on main
    sharedSnap,             \* [Files -> SharedVersions]: shared workspace
    commitSeq,              \* 0..MaxCommits: number of commits on main
    snapHistory,            \* Seq([Files -> Versions]): committed snapshots S_0, S_1, ...
    state,                  \* [Agents -> AgentStates]
    wsSnap,                 \* [Agents -> [Files -> Versions]]: worktree snapshot
    viewReads,              \* [Agents -> [Files -> OptVersions]]: versions read in current view
    readSet,                \* [Agents -> [Files -> OptVersions]]: recorded read_set
    writeBase,              \* [Agents -> [Files -> OptVersions]]: base version of modified files
    writeConflict,          \* [Agents -> [Files -> BOOLEAN]]: unresolved 3-way merge conflict (conflict=1)
    trueDeps,               \* [Agents -> [Files -> OptVersions]]: ground-truth read deps of edits
    refreshed,              \* [Agents -> BOOLEAN]: agent refreshed worktree and awaits repair
    hasRefreshed,           \* [Agents -> BOOLEAN]: True once agent entered C2 (txn.refreshed >= 1)
    launchRank,             \* [Agents -> Ranks]: launch serialization rank ("coagent_wt")
    writerRank,             \* [Files -> Ranks]: rank of last publisher per file ("coagent_wt")
    notifPending,           \* SUBSET (Agents \X Files): queued asynchronous notifications
    notifOwed,              \* SUBSET (Agents \X Files): readers invalidated by in-flight 2PC
    notifiedSinceRefresh,   \* SUBSET (Agents \X Files): active readers invalidated since refresh
    intent,                 \* [phase: IntentPhases, agent: Agents \cup {NoAgent}, newSnap: [Files -> Versions]]
    crashed,                \* BOOLEAN: coordinator crashed mid-publication
    staleCommitHappened,    \* BOOLEAN: latch set iff any commit lands with stale read/write deps
    c1StaleCommitHappened   \* BOOLEAN: latch set iff an unrefreshed C1 commit lands stale

vars == <<
    mainSnap, sharedSnap, commitSeq, snapHistory, state, wsSnap, viewReads,
    readSet, writeBase, writeConflict, trueDeps, refreshed, hasRefreshed,
    launchRank, writerRank, notifPending, notifOwed, notifiedSinceRefresh,
    intent, crashed, staleCommitHappened, c1StaleCommitHappened
>>

InitSnap  == [f \in Files |-> 1]
ZeroMap   == [f \in Files |-> 0]
FalseMap  == [f \in Files |-> FALSE]
ZeroRanks == [a \in Agents |-> 0]
ZeroFileRanks == [f \in Files |-> 0]
NoIntent  == [phase |-> "NONE", agent |-> NoAgent, newSnap |-> InitSnap]

-----------------------------------------------------------------------------
(* Helper predicates *)

HasWrites(a) == \E f \in Files : writeBase[a][f] /= 0

HasWriteConflict(a) == \E f \in Files : writeConflict[a][f]

WriteBasesMatchMain(a) ==
    \A f \in Files : writeBase[a][f] = 0 \/ writeBase[a][f] = mainSnap[f]

ReadSetMatchesMain(a) ==
    \A f \in Files : readSet[a][f] = 0 \/ readSet[a][f] = mainSnap[f]

\* CoAgent checks stale reads only against writers that launched earlier in serialization order
CoAgentReadsMatchOrder(a) ==
    \A f \in Files :
        readSet[a][f] = 0
        \/ readSet[a][f] = mainSnap[f]
        \/ writerRank[f] > launchRank[a]

\* Ground-truth check whether agent a's staged edits depend on an outdated file version
\* or carry unresolved 3-way merge conflict markers
HasGroundTruthStaleDep(a) ==
    \E f \in Files :
        \/ (trueDeps[a][f] /= 0 /\ trueDeps[a][f] /= mainSnap[f])
        \/ (writeBase[a][f] /= 0 /\ writeBase[a][f] /= mainSnap[f])
        \/ writeConflict[a][f]

\* Combined test gate on merged main (models Merge Queue & rtxn task checks when tests cover dep)
PassesTestGate(a) ==
    (Mode \in TestGatedModes /\ TestCoversStaleDep) => ~HasGroundTruthStaleDep(a)

\* Exact admission predicate of Coordinator._attempt (rtxn/coordinator.py:73-92):
\* paused check, stale read/write-base check, write_set.conflict=0, and task validator
GateAdmits(a) ==
    /\ PassesTestGate(a)
    /\ CASE Mode \in {"git", "mq", "claim"} ->
               WriteBasesMatchMain(a)
         [] Mode \in SharedModes ->
               TRUE
         [] Mode = "coagent_wt" ->
               /\ CoAgentReadsMatchOrder(a)
               /\ WriteBasesMatchMain(a)
               /\ ~HasWriteConflict(a)
         [] Mode \in TwoPCModes ->
               /\ intent.phase = "NONE"
               /\ ~crashed
               /\ ReadSetMatchesMain(a)
               /\ WriteBasesMatchMain(a)
               /\ ~HasWriteConflict(a)

\* Readers whose already-recorded viewReads are invalidated by nextSnap
InvalidatedReaders(writer, nextSnap) ==
    {<<b, f>> \in Agents \X Files :
        /\ b /= writer
        /\ state[b] \in {"ACTIVE", "VALIDATED", "REPAIR"}
        /\ viewReads[b][f] /= 0
        /\ viewReads[b][f] /= nextSnap[f]}

-----------------------------------------------------------------------------
(* Initial state: File A v1, File B v1 *)

Init ==
    /\ mainSnap = InitSnap
    /\ sharedSnap = InitSnap
    /\ commitSeq = 0
    /\ snapHistory = <<InitSnap>>
    /\ state = [a \in Agents |-> "IDLE"]
    /\ wsSnap = [a \in Agents |-> InitSnap]
    /\ viewReads = [a \in Agents |-> ZeroMap]
    /\ readSet = [a \in Agents |-> ZeroMap]
    /\ writeBase = [a \in Agents |-> ZeroMap]
    /\ writeConflict = [a \in Agents |-> FalseMap]
    /\ trueDeps = [a \in Agents |-> ZeroMap]
    /\ refreshed = [a \in Agents |-> FALSE]
    /\ hasRefreshed = [a \in Agents |-> FALSE]
    /\ launchRank = ZeroRanks
    /\ writerRank = ZeroFileRanks
    /\ notifPending = {}
    /\ notifOwed = {}
    /\ notifiedSinceRefresh = {}
    /\ intent = NoIntent
    /\ crashed = FALSE
    /\ staleCommitHappened = FALSE
    /\ c1StaleCommitHappened = FALSE

-----------------------------------------------------------------------------
(* Agent workspace actions *)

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
    /\ writeConflict' = [writeConflict EXCEPT ![a] = FalseMap]
    /\ trueDeps' = [trueDeps EXCEPT ![a] = ZeroMap]
    /\ refreshed' = [refreshed EXCEPT ![a] = FALSE]
    /\ hasRefreshed' = [hasRefreshed EXCEPT ![a] = FALSE]
    /\ launchRank' =
        IF Mode = "coagent_wt"
        THEN [launchRank EXCEPT ![a] = 1 + Cardinality({b \in Agents : launchRank[b] /= 0})]
        ELSE launchRank
    /\ UNCHANGED <<
        mainSnap, sharedSnap, commitSeq, snapHistory, writerRank,
        notifPending, notifOwed, notifiedSinceRefresh, intent, crashed,
        staleCommitHappened, c1StaleCommitHappened
       >>

ReadFile(a, f) ==
    /\ state[a] \in {"ACTIVE", "REPAIR"}
    /\ viewReads[a][f] = 0
    /\ LET v == IF Mode \in SharedModes THEN sharedSnap[f] ELSE wsSnap[a][f] IN
       /\ viewReads' = [viewReads EXCEPT ![a][f] = v]
       /\ readSet' = IF Mode \in ReadTrackedModes
                     THEN [readSet EXCEPT ![a][f] = v]
                     ELSE readSet
    /\ UNCHANGED <<
        mainSnap, sharedSnap, commitSeq, snapHistory, state, wsSnap,
        writeBase, writeConflict, trueDeps, refreshed, hasRefreshed, launchRank,
        writerRank, notifPending, notifOwed, notifiedSinceRefresh, intent,
        crashed, staleCommitHappened, c1StaleCommitHappened
       >>

WriteFile(a, f) ==
    /\ state[a] = "ACTIVE"
    /\ writeBase[a][f] = 0
    /\ (Mode = "claim" =>
        \A b \in Agents \ {a} :
            state[b] \in {"ACTIVE", "VALIDATED", "REPAIR"} => writeBase[b][f] = 0)
    /\ (Mode = "storm" =>
        \A g \in Files : readSet[a][g] = 0 \/ readSet[a][g] = sharedSnap[g])
    /\ LET baseVer == IF Mode \in SharedModes THEN mainSnap[f] ELSE wsSnap[a][f] IN
       /\ writeBase' = [writeBase EXCEPT ![a][f] = baseVer]
       /\ writeConflict' = [writeConflict EXCEPT ![a][f] = FALSE]
       /\ trueDeps' = [trueDeps EXCEPT ![a] =
            [g \in Files |-> IF viewReads[a][g] /= 0 THEN viewReads[a][g] ELSE trueDeps[a][g]]]
       /\ sharedSnap' = IF Mode \in SharedModes
                        THEN [sharedSnap EXCEPT ![f] = DirtyVer]
                        ELSE sharedSnap
    /\ UNCHANGED <<
        mainSnap, commitSeq, snapHistory, state, wsSnap, viewReads, readSet,
        refreshed, hasRefreshed, launchRank, writerRank,
        notifPending, notifOwed, notifiedSinceRefresh, intent, crashed,
        staleCommitHappened, c1StaleCommitHappened
       >>

\* STORM rejects an editor write if a previously viewed file changed in the shared workspace
StormRejectWrite(a) ==
    /\ Mode = "storm"
    /\ state[a] = "ACTIVE"
    /\ \E g \in Files : readSet[a][g] /= 0 /\ readSet[a][g] /= sharedSnap[g]
    /\ state' = [state EXCEPT ![a] = "ABORTED"]
    /\ UNCHANGED <<
        mainSnap, sharedSnap, commitSeq, snapHistory, wsSnap, viewReads,
        readSet, writeBase, writeConflict, trueDeps, refreshed, hasRefreshed,
        launchRank, writerRank, notifPending, notifOwed, notifiedSinceRefresh,
        intent, crashed, staleCommitHappened, c1StaleCommitHappened
       >>

-----------------------------------------------------------------------------
(* Validation, asynchronous notification, refresh, and repair *)

ValidateLockFree(a) ==
    /\ state[a] = "ACTIVE"
    /\ (~AllowUncooperativeC2 => ~refreshed[a])
    /\ HasWrites(a)
    /\ PassesTestGate(a)
    /\ CASE Mode \in {"git", "mq", "claim"} ->
                WriteBasesMatchMain(a)
         [] Mode \in SharedModes ->
                TRUE
         [] Mode = "coagent_wt" ->
                /\ CoAgentReadsMatchOrder(a)
                /\ WriteBasesMatchMain(a)
                /\ ~HasWriteConflict(a)
         [] Mode \in TwoPCModes ->
                /\ ReadSetMatchesMain(a)
                /\ WriteBasesMatchMain(a)
                /\ ~HasWriteConflict(a)
    /\ state' = [state EXCEPT ![a] = "VALIDATED"]
    /\ UNCHANGED <<
        mainSnap, sharedSnap, commitSeq, snapHistory, wsSnap, viewReads,
        readSet, writeBase, writeConflict, trueDeps, refreshed, hasRefreshed,
        launchRank, writerRank, notifPending, notifOwed, notifiedSinceRefresh,
        intent, crashed, staleCommitHappened, c1StaleCommitHappened
       >>

DeliverNotification(a, f) ==
    /\ Mode \in LiveNotifyModes
    /\ <<a, f>> \in notifPending
    /\ state[a] \in {"ACTIVE", "VALIDATED", "REPAIR"}
    /\ notifPending' = notifPending \ {<<a, f>>}
    /\ state' = [state EXCEPT ![a] = "REPAIR"]
    /\ refreshed' = [refreshed EXCEPT ![a] = FALSE]
    /\ hasRefreshed' = [hasRefreshed EXCEPT ![a] = TRUE]
    /\ UNCHANGED <<
        mainSnap, sharedSnap, commitSeq, snapHistory, wsSnap, viewReads,
        readSet, writeBase, writeConflict, trueDeps, launchRank,
        writerRank, notifOwed, notifiedSinceRefresh, intent, crashed,
        staleCommitHappened, c1StaleCommitHappened
       >>

RejectStaleAtGate(a) ==
    /\ Mode \in (TwoPCModes \cup {"coagent_wt", "mq"})
    /\ intent.phase = "NONE"
    /\ ~crashed
    /\ state[a] \in {"ACTIVE", "VALIDATED"}
    /\ HasWrites(a)
    /\ ~GateAdmits(a)
    /\ state' = [state EXCEPT ![a] = IF Mode = "mq" THEN "ABORTED" ELSE "REPAIR"]
    /\ refreshed' = [refreshed EXCEPT ![a] = FALSE]
    /\ notifPending' = notifPending \ {<<a, f>> : f \in Files}
    /\ UNCHANGED <<
        mainSnap, sharedSnap, commitSeq, snapHistory, wsSnap, viewReads,
        readSet, writeBase, writeConflict, trueDeps, hasRefreshed, launchRank,
        writerRank, notifOwed, notifiedSinceRefresh, intent, crashed,
        staleCommitHappened, c1StaleCommitHappened
       >>

\* Exact model of rtxn/gateway.py Session.refresh() + _rebase_writes():
\* delivers diffs, three-way merges tentative writes onto main (clean rebase or conflict=1),
\* rebases read_set onto main, increments txn.refreshed (hasRefreshed := TRUE), and sets ACTIVE.
RefreshSnapshot(a) ==
    /\ Mode \in RepairModes
    /\ intent.phase = "NONE"
    /\ ~crashed
    /\ state[a] = "REPAIR"
    /\ wsSnap[a] /= mainSnap
    /\ LET staleWrites  == {f \in Files : writeBase[a][f] /= 0 /\ writeBase[a][f] /= mainSnap[f]}
           rebasedReads == [f \in Files |->
                            IF viewReads[a][f] /= 0 THEN mainSnap[f] ELSE 0]
           rebasedBases == [f \in Files |->
                            IF writeBase[a][f] /= 0 THEN mainSnap[f] ELSE 0]
       IN
       \E conflictSet \in SUBSET staleWrites :
           /\ wsSnap' = [wsSnap EXCEPT ![a] = mainSnap]
           /\ viewReads' = [viewReads EXCEPT ![a] = rebasedReads]
           /\ readSet' = [readSet EXCEPT ![a] = rebasedReads]
           /\ writeBase' = [writeBase EXCEPT ![a] = rebasedBases]
           /\ writeConflict' = [writeConflict EXCEPT ![a] =
                [f \in Files |-> writeConflict[a][f] \/ (f \in conflictSet)]]
           /\ refreshed' = [refreshed EXCEPT ![a] = TRUE]
           /\ hasRefreshed' = [hasRefreshed EXCEPT ![a] = TRUE]
           /\ state' = [state EXCEPT ![a] = "ACTIVE"]
           /\ notifPending' = notifPending \ {<<a, f>> : f \in Files}
           /\ notifiedSinceRefresh' = notifiedSinceRefresh \ {<<a, f>> : f \in Files}
    /\ UNCHANGED <<
        mainSnap, sharedSnap, commitSeq, snapHistory,
        trueDeps, launchRank, writerRank, notifOwed, intent, crashed,
        staleCommitHappened, c1StaleCommitHappened
       >>

\* Cooperative C2 repair: agent updates staged edits and resolves any merge conflict
RepairWrite(a) ==
    /\ Mode \in RepairModes
    /\ state[a] = "ACTIVE"
    /\ refreshed[a]
    /\ HasWrites(a)
    /\ \A g \in Files : trueDeps[a][g] /= 0 => viewReads[a][g] = wsSnap[a][g]
    /\ \A g \in Files : writeBase[a][g] /= 0 => writeBase[a][g] = wsSnap[a][g]
    /\ trueDeps' = [trueDeps EXCEPT ![a] =
        [g \in Files |-> IF viewReads[a][g] /= 0 THEN viewReads[a][g]
                         ELSE IF trueDeps[a][g] /= 0 THEN wsSnap[a][g] ELSE 0]]
    /\ writeConflict' = [writeConflict EXCEPT ![a] = FalseMap]
    /\ refreshed' = [refreshed EXCEPT ![a] = FALSE]
    /\ UNCHANGED <<
        mainSnap, sharedSnap, commitSeq, snapHistory, state, wsSnap, viewReads,
        readSet, writeBase, hasRefreshed, launchRank, writerRank,
        notifPending, notifOwed, notifiedSinceRefresh, intent, crashed,
        staleCommitHappened, c1StaleCommitHappened
       >>

AbortRestart(a) ==
    /\ Mode \in (TwoPCModes \cup {"coagent_wt"})
    /\ intent.phase = "NONE"
    /\ ~crashed
    /\ (state[a] = "REPAIR" \/ (state[a] = "ACTIVE" /\ (refreshed[a] \/ HasWriteConflict(a))))
    /\ state' = [state EXCEPT ![a] = "ACTIVE"]
    /\ wsSnap' = [wsSnap EXCEPT ![a] = mainSnap]
    /\ viewReads' = [viewReads EXCEPT ![a] = ZeroMap]
    /\ readSet' = [readSet EXCEPT ![a] = ZeroMap]
    /\ writeBase' = [writeBase EXCEPT ![a] = ZeroMap]
    /\ writeConflict' = [writeConflict EXCEPT ![a] = FalseMap]
    /\ trueDeps' = [trueDeps EXCEPT ![a] = ZeroMap]
    /\ refreshed' = [refreshed EXCEPT ![a] = FALSE]
    /\ hasRefreshed' = [hasRefreshed EXCEPT ![a] = FALSE]
    /\ notifPending' = notifPending \ {<<a, f>> : f \in Files}
    /\ notifiedSinceRefresh' = notifiedSinceRefresh \ {<<a, f>> : f \in Files}
    /\ UNCHANGED <<
        mainSnap, sharedSnap, commitSeq, snapHistory, launchRank, writerRank,
        notifOwed, intent, crashed, staleCommitHappened, c1StaleCommitHappened
       >>

-----------------------------------------------------------------------------
(* Publication actions across Baseline and Proposed modes *)

\* For plain files, this marks task completion. Writes are already visible.
BaselineCommit(a) ==
    /\ Mode \in (SharedModes \cup {"git", "mq", "claim", "coagent_wt"})
    /\ commitSeq < MaxCommits
    /\ state[a] \in {"ACTIVE", "VALIDATED"}
    /\ HasWrites(a)
    /\ GateAdmits(a)
    /\ LET newVer   == commitSeq + 2
           nextSnap == [f \in Files |-> IF writeBase[a][f] /= 0 THEN newVer ELSE mainSnap[f]]
           badDep   == HasGroundTruthStaleDep(a)
           owed     == InvalidatedReaders(a, nextSnap)
       IN
       /\ staleCommitHappened' = (staleCommitHappened \/ badDep)
       /\ c1StaleCommitHappened' =
            (c1StaleCommitHappened \/ (~hasRefreshed[a] /\ badDep))
       /\ mainSnap' = nextSnap
       /\ sharedSnap' = IF Mode \in SharedModes
                        THEN [f \in Files |->
                                IF writeBase[a][f] /= 0 THEN newVer ELSE sharedSnap[f]]
                        ELSE sharedSnap
       /\ writerRank' = IF Mode = "coagent_wt"
                        THEN [f \in Files |->
                                IF writeBase[a][f] /= 0 THEN launchRank[a] ELSE writerRank[f]]
                        ELSE writerRank
       /\ commitSeq' = commitSeq + 1
       /\ snapHistory' = Append(snapHistory, nextSnap)
       /\ state' = [state EXCEPT ![a] = "COMMITTED"]
       /\ notifiedSinceRefresh' = (notifiedSinceRefresh \ {<<a, f>> : f \in Files}) \cup owed
    /\ UNCHANGED <<
        wsSnap, viewReads, readSet, writeBase, writeConflict, trueDeps, refreshed,
        hasRefreshed, launchRank, notifPending, notifOwed, intent, crashed
       >>

\* Same-file merge conflict abort in worktree baselines without repair
BaselineConflictAbort(a) ==
    /\ Mode \in {"git", "mq", "claim"}
    /\ state[a] \in {"ACTIVE", "VALIDATED"}
    /\ HasWrites(a)
    /\ ~WriteBasesMatchMain(a)
    /\ state' = [state EXCEPT ![a] = "ABORTED"]
    /\ UNCHANGED <<
        mainSnap, sharedSnap, commitSeq, snapHistory, wsSnap, viewReads,
        readSet, writeBase, writeConflict, trueDeps, refreshed, hasRefreshed,
        launchRank, writerRank, notifPending, notifOwed, notifiedSinceRefresh,
        intent, crashed, staleCommitHappened, c1StaleCommitHappened
       >>

\* Two-phase commit Step 1: Validate against main and write durable PREPARED intent
PrepareIntent(a) ==
    /\ Mode \in TwoPCModes
    /\ commitSeq < MaxCommits
    /\ state[a] = "VALIDATED"
    /\ GateAdmits(a)
    /\ LET newVer   == commitSeq + 2
           nextSnap == [f \in Files |-> IF writeBase[a][f] /= 0 THEN newVer ELSE mainSnap[f]]
           owed     == InvalidatedReaders(a, nextSnap)
       IN
       /\ intent' = [phase |-> "PREPARED", agent |-> a, newSnap |-> nextSnap]
       /\ notifOwed' = owed
    /\ UNCHANGED <<
        mainSnap, sharedSnap, commitSeq, snapHistory, state, wsSnap, viewReads,
        readSet, writeBase, writeConflict, trueDeps, refreshed, hasRefreshed,
        launchRank, writerRank, notifPending, notifiedSinceRefresh, crashed,
        staleCommitHappened, c1StaleCommitHappened
       >>

\* Two-phase commit Step 2: Hook-guarded atomic compare-and-swap advances main
ExecuteRefCAS ==
    /\ Mode \in TwoPCModes
    /\ ~crashed
    /\ intent.phase = "PREPARED"
    /\ LET a      == intent.agent
           badDep == HasGroundTruthStaleDep(a)
       IN
       /\ staleCommitHappened' = (staleCommitHappened \/ badDep)
       /\ c1StaleCommitHappened' =
            (c1StaleCommitHappened \/ (~hasRefreshed[a] /\ badDep))
       /\ mainSnap' = intent.newSnap
       /\ commitSeq' = commitSeq + 1
       /\ snapHistory' = Append(snapHistory, intent.newSnap)
       /\ intent' = [intent EXCEPT !.phase = "CAS_DONE"]
    /\ UNCHANGED <<
        sharedSnap, state, wsSnap, viewReads, readSet, writeBase, writeConflict,
        trueDeps, refreshed, hasRefreshed, launchRank, writerRank,
        notifPending, notifOwed, notifiedSinceRefresh, crashed
       >>

\* Two-phase commit Step 3: Finalize publication and enqueue live notifications (if supported)
FinalizePublish ==
    /\ Mode \in TwoPCModes
    /\ ~crashed
    /\ intent.phase = "CAS_DONE"
    /\ LET a == intent.agent IN
       /\ state' = [state EXCEPT ![a] = "COMMITTED"]
       /\ notifPending' =
            IF Mode \in LiveNotifyModes
            THEN (notifPending \ {<<a, f>> : f \in Files}) \cup notifOwed
            ELSE notifPending \ {<<a, f>> : f \in Files}
       /\ notifiedSinceRefresh' =
            (notifiedSinceRefresh \ {<<a, f>> : f \in Files}) \cup notifOwed
       /\ notifOwed' = {}
       /\ intent' = NoIntent
    /\ UNCHANGED <<
        mainSnap, sharedSnap, commitSeq, snapHistory, wsSnap, viewReads,
        readSet, writeBase, writeConflict, trueDeps, refreshed, hasRefreshed,
        launchRank, writerRank, crashed, staleCommitHappened,
        c1StaleCommitHappened
       >>

\* Optional fault injection: coordinator crashes mid-2PC (before or after RefCAS)
CoordinatorCrash ==
    /\ Mode \in TwoPCModes
    /\ EnableCrash
    /\ ~crashed
    /\ intent.phase \in {"PREPARED", "CAS_DONE"}
    /\ crashed' = TRUE
    /\ UNCHANGED <<
        mainSnap, sharedSnap, commitSeq, snapHistory, state, wsSnap, viewReads,
        readSet, writeBase, writeConflict, trueDeps, refreshed, hasRefreshed,
        launchRank, writerRank, notifPending, notifOwed, notifiedSinceRefresh,
        intent, staleCommitHappened, c1StaleCommitHappened
       >>

\* Crash recovery: with durable intent ("rtxn"), rolls post-CAS notifications forward;
\* without durable intent ("rtxn_nointent"), post-CAS crash loses pending notification state.
CoordinatorRecover ==
    /\ Mode \in TwoPCModes
    /\ crashed
    /\ IF intent.phase = "PREPARED"
       THEN /\ state' = [state EXCEPT ![intent.agent] = "ACTIVE"]
            /\ intent' = NoIntent
            /\ notifOwed' = {}
            /\ UNCHANGED <<notifPending, notifiedSinceRefresh>>
       ELSE /\ state' = [state EXCEPT ![intent.agent] = "COMMITTED"]
            /\ notifPending' =
                IF Mode = "rtxn"
                THEN (notifPending \ {<<intent.agent, f>> : f \in Files}) \cup notifOwed
                ELSE notifPending \ {<<intent.agent, f>> : f \in Files}
            /\ notifiedSinceRefresh' =
                (notifiedSinceRefresh \ {<<intent.agent, f>> : f \in Files}) \cup notifOwed
            /\ notifOwed' = {}
            /\ intent' = NoIntent
    /\ crashed' = FALSE
    /\ UNCHANGED <<
        mainSnap, sharedSnap, commitSeq, snapHistory, wsSnap, viewReads,
        readSet, writeBase, writeConflict, trueDeps, refreshed, hasRefreshed,
        launchRank, writerRank, staleCommitHappened, c1StaleCommitHappened
       >>

\* Stuttering once commit budget is reached or no active work can advance
Terminated ==
    /\ intent.phase = "NONE"
    /\ ~crashed
    /\ (commitSeq = MaxCommits
        \/ \A a \in Agents : state[a] \in {"COMMITTED", "ABORTED"}
        \/ (Mode = "claim" /\ \A ag \in Agents :
                state[ag] \in {"COMMITTED", "ABORTED"}
                \/ (~HasWrites(ag) /\ \A f \in Files : \E b \in Agents \ {ag} :
                        state[b] \in {"ACTIVE", "VALIDATED", "REPAIR"} /\ writeBase[b][f] /= 0)))
    /\ UNCHANGED vars

-----------------------------------------------------------------------------
(* Next-state relation *)

Next ==
    \/ \E a \in Agents :
        \/ Begin(a)
        \/ StormRejectWrite(a)
        \/ ValidateLockFree(a)
        \/ RejectStaleAtGate(a)
        \/ RefreshSnapshot(a)
        \/ RepairWrite(a)
        \/ AbortRestart(a)
        \/ BaselineCommit(a)
        \/ BaselineConflictAbort(a)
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
    /\ sharedSnap \in [Files -> SharedVersions]
    /\ commitSeq \in 0..MaxCommits
    /\ state \in [Agents -> AgentStates]
    /\ wsSnap \in [Agents -> [Files -> Versions]]
    /\ viewReads \in [Agents -> [Files -> OptVersions]]
    /\ readSet \in [Agents -> [Files -> OptVersions]]
    /\ writeBase \in [Agents -> [Files -> OptVersions]]
    /\ writeConflict \in [Agents -> [Files -> BOOLEAN]]
    /\ trueDeps \in [Agents -> [Files -> OptVersions]]
    /\ refreshed \in [Agents -> BOOLEAN]
    /\ hasRefreshed \in [Agents -> BOOLEAN]
    /\ launchRank \in [Agents -> Ranks]
    /\ writerRank \in [Files -> Ranks]
    /\ notifPending \subseteq (Agents \X Files)
    /\ notifOwed \subseteq (Agents \X Files)
    /\ notifiedSinceRefresh \subseteq (Agents \X Files)
    /\ intent.phase \in IntentPhases
    /\ intent.agent \in (Agents \cup {NoAgent})
    /\ intent.newSnap \in [Files -> Versions]
    /\ crashed \in BOOLEAN
    /\ staleCommitHappened \in BOOLEAN
    /\ c1StaleCommitHappened \in BOOLEAN

\* Property 1 (Snapshot Consistency):
\* Every file read in an agent's active view comes from a single committed logical snapshot.
SnapshotConsistency ==
    \A a \in Agents :
        state[a] \in {"ACTIVE", "VALIDATED", "REPAIR"} =>
            /\ \E i \in 1..Len(snapHistory) : wsSnap[a] = snapHistory[i]
            /\ \A f \in Files :
                viewReads[a][f] /= 0 => viewReads[a][f] = wsSnap[a][f]

\* Property 2a (Unconditional C1 Commit Consistency):
\* Unrefreshed first-publisher commits never publish stale read/write dependencies,
\* even if other C2 agents ignore refresh diffs and no test covers the dependency.
C1CommitConsistency ==
    ~c1StaleCommitHappened

\* Property 2b (Full Commit Consistency across C1 and C2):
\* Holds under cooperative diff repair or covering gate tests; fails in C2 without tests if diff ignored (R5b).
CommitConsistency ==
    ~staleCommitHappened

\* Protocol-recognized conflict on file f for agent a
ProtocolDetectsConflict(a, f) ==
    CASE Mode \in {"git", "mq", "claim"} ->
            (writeBase[a][f] /= 0 /\ writeBase[a][f] /= mainSnap[f])
            \/ (Mode = "mq" /\ TestCoversStaleDep /\ ~PassesTestGate(a))
      [] Mode \in SharedModes ->
            FALSE
      [] Mode = "coagent_wt" ->
            /\ ((readSet[a][f] /= 0 /\ readSet[a][f] /= mainSnap[f] /\ writerRank[f] <= launchRank[a])
                \/ (writeBase[a][f] /= 0 /\ writeBase[a][f] /= mainSnap[f])
                \/ HasWriteConflict(a))
            /\ ~GateAdmits(a)
      [] Mode \in TwoPCModes ->
            \/ (~AllowUncooperativeC2 /\ refreshed[a])
            \/ /\ ((readSet[a][f] /= 0 /\ readSet[a][f] /= mainSnap[f])
                   \/ (writeBase[a][f] /= 0 /\ writeBase[a][f] /= mainSnap[f])
                   \/ HasWriteConflict(a)
                   \/ (TestCoversStaleDep /\ ~PassesTestGate(a)))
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

\* Property 4 (In-Flight Notification):
\* Every pre-existing active reader whose read was invalidated has a queued notice in-flight.
InFlightNotification ==
    (intent.phase = "NONE" /\ ~crashed) =>
        \A a \in Agents, f \in Files :
            (state[a] \in {"ACTIVE", "VALIDATED"} /\ <<a, f>> \in notifiedSinceRefresh)
                => <<a, f>> \in notifPending

\* Property 5 (Split-State 2PC Notification Integrity):
\* Once any 2PC publication settles (including after crash recovery), no owed notice is lost.
NotificationIntegrity ==
    (Mode \in LiveNotifyModes /\ intent.phase = "NONE" /\ ~crashed) =>
        /\ notifOwed = {}
        /\ InFlightNotification

AgentFileSymmetry == Permutations(Agents) \cup Permutations(Files)

=============================================================================
