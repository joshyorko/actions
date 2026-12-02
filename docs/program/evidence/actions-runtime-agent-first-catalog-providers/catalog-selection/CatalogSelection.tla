---- MODULE CatalogSelection ----
EXTENDS Naturals

CONSTANTS BindGeneration, EnforceEligibility, DispatchCaptured
VARIABLES current, selected, requested, captured, eligible, seen

vars == <<current, selected, requested, captured, eligible, seen>>
Generations == {1, 2}
Init ==
    /\ current = 1
    /\ selected = 0
    /\ requested = 0
    /\ captured = 0
    /\ eligible = FALSE
    /\ seen = 0

Search ==
    /\ captured = 0
    /\ selected' = current
    /\ UNCHANGED <<current, requested, captured, eligible, seen>>

Reload ==
    /\ current = 1
    /\ current' = 2
    /\ UNCHANGED <<selected, requested, captured, eligible, seen>>

Request(isReadOnly) ==
    /\ captured = 0
    /\ selected \in Generations
    /\ (BindGeneration => selected = current)
    /\ (EnforceEligibility => isReadOnly)
    /\ requested' = selected
    /\ captured' = current
    /\ eligible' = isReadOnly
    /\ seen' = 0
    /\ UNCHANGED <<current, selected>>

Dispatch ==
    /\ captured \in Generations
    /\ seen = 0
    /\ seen' = IF DispatchCaptured THEN captured ELSE current
    /\ UNCHANGED <<current, selected, requested, captured, eligible>>

Done == seen # 0 /\ UNCHANGED vars
Next == Search \/ Reload \/ Request(TRUE) \/ Request(FALSE) \/ Dispatch \/ Done
Spec == Init /\ [][Next]_vars
ExactSelectedGeneration == seen = 0 \/ requested = seen
OnlyEligibleCalls == seen = 0 \/ eligible
====
