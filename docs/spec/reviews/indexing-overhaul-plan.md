# Indexing overhaul: plan

Why, what changes, and how it is checked. Design: [indexing](../../design/indexing.md).

## What went wrong in the first real runs

One deployment indexed two storage locations: A on local disk (`accept_external_changes: false`),
B on an SMB share.

| # | Seen | Cause |
|---|---|---|
| 1 | A: every index, full and incremental, fails within 4 s with `StatementTooComplex: stack depth limit exceeded` | Unchanged copies are marked as seen in one `UPDATE ... WHERE (id, generation) IN (...)` with one pair per file. With `batch_size: 10000` that was about 9,700 pairs, more than Postgres can parse |
| 2 | B: the only run fails after 9 minutes and indexing never gets further | 16 files are listed but may not be read (`STATUS_ACCESS_DENIED`). One failed file fails its whole batch, the cursor stays before the batch, and no follow-up run starts. Every later run would repeat the same 8,300 files and stop at the same place |
| 3 | A: 192 runs to index one store, most of them about 10 s long and adding 5 to 100 files | `batch.max_bytes` was not set, so its 1 GB default ended each run, whatever `max_files` and `max_duration` said |
| 4 | A: each of those runs takes at least 8 s even for 5 files | Every follow-up lists the whole store from the top to find its place, and a finished listing is walked a second time |
| 5 | Failed runs log 1.2 MB each | The database error text holds the whole statement and its parameters, and is logged three times |
| 6 | Nobody can tell what is going on | Progress is only in the Prefect logs, spread over 192 runs with random names; one task covers up to 10,000 files and says nothing until it ends |

## What changes

1. **One index.** The flows `index_full` and `index_incremental` become one flow, `index(project,
   storage_location, scope)`. They already did the same work: list, compare size and mtime, hash what
   is new or changed. The incremental index only saved time when `incremental_prefixes` was set, and
   never noticed removed files. Now every index does all of it. `scope: recent` is the same index
   over the recent folders only, and exists only when the project configures `index.recent`.
2. **One deployment**, `index/index`, with one schedule per storage location (and scope) that carries
   its parameters. The old per-storage-location deployments are deleted on start.
3. **No batches in the configuration.** `batch_size`, `batch`, `retrigger`, `pause_between_runs` and
   `lock_timeout` go. A run works for at most `HELIOPUDDLE_INDEX_MAX_RUN_TIME` (default `15m`, for
   every project), stops after the current file, and starts the next run at once if work remains.
   When nothing remains, the next run is the next scheduled one.
4. **Never the same files twice.** The position is saved every few seconds, after every file it
   covers. A follow-up run goes straight to it without listing the folders before it. The second
   walk of the listing goes: a file that appears behind the position is found by the next index.
5. **A bad file never stops the index.** It is recorded as a problem (path and reason), passed, and
   tried again by the next index. After 10 failures in a row the storage location itself is
   checked: if it does not answer the run fails, and keeps its position before those files.
6. **An interrupted index continues.** Starting the server submits a run for every storage location
   with an unfinished index, not only for those never indexed.
7. **Visible in the UI.** Progress is saved in `index_progress` as the run works. The storage
   location page shows what is happening now (state, folder, counts, share done), the problem files,
   the last finished index and the schedule, and refreshes itself while an index runs. The storage
   list shows the state of each storage location.
8. Statements are bounded, and database errors no longer carry their parameters.

This is a breaking change of the `index:` settings. A project file with an old key stops startup
with a message that names the new key.

## Checks

Unit tests for every point above, against the diff rules that stay; Postgres integration test
marking 5,000 copies as seen; integration test of the single deployment, its schedules and a run that
continues; UI tests of each state; then the pull request image on a test environment.
