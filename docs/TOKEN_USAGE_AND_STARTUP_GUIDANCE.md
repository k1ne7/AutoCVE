# Token usage and startup configuration

The token usage page at `/token-usage` reports the current user's daily, selected-range and lifetime usage. Task rows distinguish selected-range totals from task lifetime totals. Task and record endpoints enforce ownership.

Usage is recorded at provider request boundaries. Request attempts, including retries and interrupted streams, use stable IDs and retain status and raw usage. Reported counts, estimates, missing usage, pending requests and historical records are displayed separately. Cached and reasoning subcounts must not be added again to totals that already contain them.

A persistent outbox under the uploads volume retains writes that fail temporarily. Startup, subsequent calls and shutdown replay pending records using idempotent database updates. If both accounting storage paths are unavailable, a new unrecorded provider request is refused. A killed process or an interrupted upstream stream can leave a pending or missing count. The application cannot reconstruct exact provider usage that was never returned.

Alembic migrations add the usage ledger and request metadata without replacing historical token values. Historical backfill is optional and cannot recover calls that were never logged. Do not treat old partial event totals as a complete billing history.

The one-click startup dialog accepts supplementary instructions and structured configuration. It validates input, preserves text after failed submission, clears new fields after successful submission or cancellation, and exposes saved startup settings in a read-only view. Supplementary instructions are passed to the existing initial message flow. Their presence does not guarantee model compliance.

The form uses an independent scroll container, with the header and actions kept visible. Unicode limits use code points consistently with the backend. Invalid or excessive keywords produce validation errors instead of disappearing silently.

Current records are stored in dedicated fields, with read compatibility for older summary snapshots. Batch summary refreshes preserve startup metadata. Per-user model credentials remain in the existing encrypted configuration storage and are not part of these source changes.

Regression tests include `test_request_metering.py`, `test_token_usage_accounting.py` and `test_startup_guidance_storage.py` in `backend/tests`. PostgreSQL tests use an explicitly supplied disposable `USAGE_TEST_URL`. Browser fixtures in `frontend/tests/usage-ui` use mock APIs and do not launch actual audit jobs.
