# workflow
- `gates.py`: risk-based gate pipeline (dept tests, CI, QA, QA+review, review, security, supervisor, human) and the integration guard (tamper check, overrides).
- `watchdog.py`: supervision loop — slow runs, rework loops, spend spikes, stale human items, stalls.
