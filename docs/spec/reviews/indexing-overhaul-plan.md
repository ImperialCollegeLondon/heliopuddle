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

## Found by the adversarial review

Three reviewers attacked the first version. What they broke, and the rule that came out of it:

| Found | Now |
|---|---|
| An unmounted or empty root soft-deleted the whole catalogue (also in 0.3) | A missing or empty root fails the run when hp knows files there, checked again before each page of removals |
| Files gone from an SMB share were reported as problems, not as gone | Every backend's "not found" is one error (`storage/backend_errors.py`) |
| One name that is not UTF-8, or one impossible time, stopped every index | It is a problem of that file |
| Runs that waited for the storage location filled the places for running flows; a next run that met a copy gave up, and the index stopped silently | Waits are a minute; one run tries again 5 minutes later |
| Late or repeated next runs started another index | A run hands the index over by name (`continues`) |
| An outage between unchanged files was blamed on the files | Only an answer from the store ends a row of failures |
| A failed summary artifact ended the chain | It is only logged |
| Old clients always send `mode`, which the API refused | It is ignored |
| Restarting the server un-paused the deployment; a run that died while starting blocked indexing on start | Both fixed |
| Some 40 status requests at once froze the server: each waits for an API request the same process serves | One request per page, at most 4 answered at once |
| A signed-out page kept its last status without a word, and its requests broke a sign-in in another window | It stops and says so; after errors it says since when it is not up to date |
| An index of the recent folders hid the problems of the whole one | They stay until the next index of everything (`last_all_result`) |
| Backend errors were stored with the credentials they quote | They are redacted (STO-16) |
| Verifying a large file, or listing folders without files, showed as "stopped" and ignored the time limit | Both save progress; a folder is a position too |
| Refreshing lost the keyboard focus and the place in the list of problems | Both are kept, and changes of state are announced |

Then, on the owner's request: unreadable files are flagged in the catalogue ("Needs attention"),
failed runs use Prefect's retries, and an empty storage location is an error unless it is new.
Prefect's flow retries wait inside the process, so only one run per storage location waits.
