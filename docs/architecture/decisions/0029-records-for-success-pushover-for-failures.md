# ADR-0029: Records for Success, Pushover for Failures and Recoveries

**Status**: Accepted

**Date**: 2026-12-08

**Amends**: ADR-0022 (Pushover workflow notifications)

**Context**:

ADR-0022 pushed every run's outcome to Pushover, so a "✅ Binance Futures DB Updated" notice arrived at priority 0 every day. The owner's notice rule of 2026-12-06 applies to every scheduled job: routine success and status go to the owner's records store (one Firestore document per event, append only, kept forever); Pushover is for failures only; a "recovered" notice stays on Pushover paired with the page it closes, plus a record; and the old notification path is pruned in the same change.

The records store's other writers authenticate with X.509 client certificates through Google workload identity federation (no service-account key exists). A GitHub-hosted runner can do the same with its own GitHub OIDC token, which needs no stored credential at all.

**Decision**:

1. **One step, `Report run outcome`**, runs `.github/scripts/report_run.py` (stdlib only, system `python3`, so it still runs when the uv setup failed) on every status. It replaces the `Send Pushover Notification` step.
2. **Every outcome is a record**: success → `ok`, failure → `failed`, cancelled → `warning`, with the run's statistics in `extra`. Source `binance-futures-availability/update-database`, host `github-actions`. The document id is derived from repository, run id and attempt, and the write is create-only (`exists: false`), so a retried write finds ALREADY_EXISTS and counts as delivered.
3. **Pushover only when the state changes**: a failure or cancellation pages only when the previous completed run did not already page (its conclusion was not `failure`, `cancelled`, `timed_out` or `startup_failure`); a repeat inside a failing streak is a record only. When the previous run cannot be looked up, a failure pages (a duplicate is better than a missed page). The first success after a paged run sends "✅ DB Update Recovered". A routine success sends nothing. So a failing streak sends one page and one recovery.
4. **Credential: the job's GitHub OIDC token**, exchanged at Google STS through an OIDC provider in the records store's workload identity pool, then a direct Firestore `commit`. The job needs `id-token: write` (OIDC) and `actions: read` (previous run's conclusion). Configuration is three repository variables, not secrets: `RECORDS_GCP_PROJECT`, `RECORDS_WIF_PROVIDER` (the provider's resource name, `projects/<number>/locations/global/workloadIdentityPools/<pool>/providers/<provider>`) and `RECORDS_AREA` (the store's area name, required by its schema; kept out of this public repository).
5. **Best effort**: a missing variable, a refused token or a failed write is a warning annotation on the run, never a failed job (volume-style exception to ADR-0003: notification is not data).

**Consequences**:

- No daily success push. The run's summary page and the record carry the statistics.
- Until the provider and the three variables exist, the record is skipped with a warning on each run, and a routine success leaves no trace outside GitHub. Set them up before this change ships.
- The provider's attribute condition decides which workflow may write; disabling the provider cuts this writer off alone, without touching the store's other writers.
