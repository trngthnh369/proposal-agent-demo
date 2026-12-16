# eval

The 10 synthetic eval briefs in `briefs/` landed in P2 and are frozen; they are **not**
embedded by the P3 seed and do not take part in threshold measurement.
They are held out for P9 (eval).
The manifest, thresholds, committed reports (`reports/`) and the run harness arrive in P9.

Retrieval threshold measurement in P3 uses a separate set of probe briefs under
`data/briefs/probes/` so the eval briefs stay unseen by the system that is later evaluated.
