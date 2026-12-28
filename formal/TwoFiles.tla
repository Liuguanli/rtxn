------------------------------ MODULE TwoFiles -------------------------------
EXTENDS AgentConcurrency

CONSTANTS SourceWriter, SourceFile
ASSUME /\ Cardinality(Agents) = 2 /\ SourceWriter \in Agents
       /\ Cardinality(Files) = 2 /\ SourceFile \in Files

\* Each task writes its own file and can read only the other file.
\* A dirty read must therefore come from the other task, never from itself.
DisjointEdits ==
    \A a \in Agents, f \in Files :
        IF (a = SourceWriter) <=> (f = SourceFile)
        THEN viewReads[a][f] = 0
        ELSE writeBase[a][f] = 0

PairStep == Next /\ DisjointEdits'
PairSpec == Init /\ [][PairStep]_vars

=============================================================================
