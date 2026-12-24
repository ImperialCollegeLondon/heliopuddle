# Services requirements (`SVC`)

**SVC-01 (M1)** `server start` registers and serves the services' deployments
(`verify_files` in M1) with `prefect.serve()`. When `PREFECT_API_URL` is
unset, it starts an embedded Prefect server child process (`PREFECT_HOME`
under the data dir), waits for `/health`, and stops it on exit. When
`PREFECT_API_URL` is set and `{url}/health` fails, startup exits non-zero with
a clear message. The embedded server keeps the leases of its concurrency limits
on disk, so that the slots of runs that were killed with it become free again.
*Verify:* integration tests for both cases.

**SVC-02 (M1)** The Prefect task `verify_file(file_storage_location_id)` re-hashes
the copy in the store. On a match with the registered hash it sets `available`
and records size, mtime, hash and `last_seen_at`; on a mismatch or a missing
file it sets `unknown`. An object whose stat size differs from the registered
size is `unknown` without being read (it cannot match), and a register (which a
client may repeat at will) of an `unknown` copy whose size and mtime are those
recorded at its last mismatch keeps that result without reading the object
again (amended M7). The API calls it inline during register. The flow
`verify_files(file_storage_location_ids)` runs the same task for many files
and is a served deployment. Given the same copy, both paths give the same
result.
*Verify:* unit tests for the task (match, mismatch, missing) under
`prefect_test_harness`; the flow over several files; integration test
submitting the deployment; unit tests counting content reads for a wrong
declared size, a repeated failed register and a changed object.

**SVC-07 (M2)** The Prefect task `delete_file(file_id)` marks every copy
`deleting`, deletes each from its storage location (an already-missing object
counts as deleted), marks copies `deleted`, sets `file.deleted_at` and
`updated_by`, and recomputes `is_latest`. If a store delete fails the copy
stays `deleting`. The flow `delete_files(file_ids)` runs the same task over
many files and is served as the deployment `delete_files/delete-files`.
*Verify:* unit tests for the task and flow; integration test submitting the
deployment.

**SVC-03 (M3, amended M7B)** There is one index: `index(project,
storage_location, scope="all")` lists the whole storage location and brings the
DB in line with it. With `accept_external_changes: true`: a new file
is added (version from the path rules, md5 hashed — native md5 where the
backend has one — copy `available`, `created_by` `heliopuddle:index`); same
size and mtime → `last_seen_at` updated; size or mtime changed → re-hashed and,
if the hash changed, the file's hash and size are updated (copy stays
`available`); a file in the DB but gone from the store → copy `deleted`, the
file soft-deleted when no live copies remain, and latest recomputed. With
`false`: new → recorded with an `unknown` copy, changed → `unknown`, gone →
`missing`. Skipped: `*.hp-tmp` owned by an operation (orphans are swept), files
modified within `index.settle_time`, and `pending`/`deleting` copies younger
than `index.reverify_after`. Adopting an existing tree gives every file the
right version, series and latest.
A backend-reported md5 is only an indexing shortcut to avoid reading objects;
`verify_file` and accept always read the content.
*Verify:* unit tests on `file://` for every row of the diff table in both
modes; a forged native md5 is caught by verify and accept; integration tests on
Azurite.

**SVC-08 (M3, amended M7B)** With `scope="recent"` an index does the same for
the folders of `index.recent.folders` only (strftime templates such as
`science/{date:%Y/%m/%d}`, expanded for each day in `index.recent.lookback`).
Files gone from those folders are recorded; nothing outside them is touched, and
`last_full_at` does not change. Without `index.recent` it is refused.
*Verify:* unit tests: templates and lookback, removals only below the folders.

**SVC-09 (M3, amended M7B)** hp serves one index deployment,
`index_storage_location/index-storage-location`. Every active storage location
has a schedule on it, with its own parameters, for `index.schedule` (scope
`all`) and `index.recent.schedule` (scope `recent`), both optional. Schedules
no longer in config, and the per-storage-location deployments of earlier
releases, are deleted on start; a schedule paused in Prefect stays paused.
On start a run is submitted for each active storage location that has no
`last_full_at` (adoption) or has an unfinished index. A run holds
`hp_concurrency("storage-location:<p>:<sl>")`; one that cannot get it for a
minute ends well and one run tries again 5 minutes later. A run ends at once if
the index is going on already. Each run returns the counts so far and publishes them as a Prefect
markdown artifact.
*Verify:* unit tests (deployment, schedules); tests with a real Prefect API
(schedules and parameters registered, old deployments deleted, a paused
schedule kept); integration test (adoption completes on start, a run waits
while the storage location is held).

**SVC-10 (M3)** An index re-verifies `pending` copies older than
`index.reverify_after` with `verify_file`, and retries `deleting` copies older
than the same threshold with `delete_file`.
*Verify:* unit tests.

**SVC-11 (M3)** Verify results are applied only if the copy's generation,
live state and expected hash are unchanged since the verify started
([operations](../../design/operations.md)).
*Verify:* interleaving tests: verify vs overwrite, verify vs delete.

**SVC-12 (M3)** Changing a storage location's URL logs a loud warning; copies
keep their hash and size but become `pending` (no token) with observations
cleared, generations bump and index progress resets; startup fails if the new
root is unusable; the index submitted on start re-checks each copy (match →
`available`, mismatch → `unknown`, absent → `deleted`/`missing`).
*Verify:* unit and integration tests.

**SVC-13 (M3, amended M7B)** The slugs of index schedules include the project
and storage-location ids (`p<id>-sl<id>-<project>-<sl>-<scope>`), so no two
storage locations share one; every submission passes explicit parameters.
*Verify:* unit test with `alpha-beta`/`primary` and `alpha`/`beta-primary`;
test with a real Prefect API.

**SVC-14 (M3, amended M7B)** A file skipped because it was modified within
`settle_time` is picked up by the next index, whatever its mtime. An mtime further
in the future than `settle_time` is not waited for.
*Verify:* unit test.

**SVC-15 (M3, amended M7B)** Failure semantics: an expected incomplete delete
returns `200` with state `deleting`; an unexpected delete error returns `500`;
index repair results are inspected — an incomplete repair is counted as
`failed` and listed with the index's problems (SVC-35), never reported as done.
*Verify:* unit tests.

**SVC-16 (M3)** Observations are consistent: verify checks registered size,
stored size and hash together (any mismatch → `unknown`); the indexer stats,
hashes, then stats again and skips a file that changed meanwhile, so size,
mtime and hash always describe one observation.
*Verify:* unit tests (size-mismatch register; file changing during hashing).

**SVC-17 (M3)** Index scale: listing streams one directory at a time (`fs.ls(detail=True)`, as `fs.walk(detail=True)` does) without
building the whole tree in memory or sorting it; removals are detected without
an in-memory path set (listed copies get `last_seen_at` = listing start;
removals are older ones); a run that continues does not list the folders before its
position; `recompute_latest` selects the top eligible version
in SQL without loading every member.
*Verify:* scale tests (e.g. 20k files, a 2k-version series) with time bounds.

**SVC-18 (M3)** Concurrent first starts are idempotent: concurrency-limit
creation tolerates conflicts by re-reading; index runs on start are submitted with a
Prefect idempotency key per storage location and generation, so racing starts
create one run. A run that a killed server left about to start does not count.
*Verify:* unit tests with racing probes; integration test with two processes.

**SVC-04 (M4, amended M6A)** Match criteria select exactly the expected
files: include/exclude globs, where a glob that matches a folder also matches
every file below it (amended M7); `is_latest` (`null` every version, `true` latest
only, `false` all but the latest); ignored-file exclusion; and `age`, any
combination of `modified`, `created`, `content_date` and `arrived`, each with
`older_than` and/or `younger_than` given as a duration or an absolute ISO
date/time, all of which must hold. `modified` is the source copy's mtime,
falling back to when hp first recorded the file; `created` is when hp first
recorded the file; a missing `content_date` never matches; `arrived` is the
source copy's `arrived_at` (SVC-29). SQL pre-filters available source copies,
latest, every age bound, escaped glob prefixes and not ignored; Python then
matches globs exactly. The removed `older_than`, `age_by`,
`content_date_after` and `content_date_before` match keys are rejected.
*Verify:* table-driven golden-dataset tests over every field, both bounds,
ranges, absolute dates and combinations.

**SVC-05 (M4, amended M6A)** Incremental runs select new/changed files or
copies, latest flips and files that crossed any relative `older_than` bound
(on any age field) since the previous selection window; a first incremental
run behaves as full. Full mode
evaluates the whole index. Latest flips update each changed file's timestamp.
Rule and storage-location limits prevent overlapping rule runs/transfers.
*Verify:* unit selection tests and integration tests with Prefect.

**SVC-19 (M4)** `transfer_file` checks space, decides whether the destination
can be written, owns it with a renewable token, writes directly only when
absent (otherwise stages/publishes), reads back to verify, and marks available
under the guard. Move deletes only the original source generation/hash.
Same-filesystem copies use `fs.copy` when the backend capability allows it;
others stream. Expired tokens are repaired by indexing.
*Verify:* task tests and M3-style interleavings against uploads, overwrites,
deletes, index and storage URL changes.

**SVC-20 (M4)** A delete rule removes only the source storage-location copy
through STO-13's guarded delete. The file is soft-deleted only when no live
copies remain.
*Verify:* multi-copy task tests and guarded-delete interleavings.

**SVC-21 (M4)** `run_rule` serves deployments named
`rule-p<pid>-<project>-<rule>`, cron or on-demand. Reject duplicates and remove
stale deployments on start. Hold `hp_concurrency("rule:<p>:<name>")` and both
transfer storage-location limits; deployment concurrency is 1, `ENQUEUE`, so
a continuation or queued follow-up waits for the slot instead of being
cancelled.
Counts and per-file outcomes go to flow-run logs, with no rule artifact.
Any failed file fails the run. Dry run logs `would_*` and changes neither
store nor DB.
*Verify:* unit flow/deployment tests and real Prefect integration tests.

**SVC-22 (M4)** `(updated_at, id)` keyset watermarks never skip files sharing
a timestamp, including across batch and retrigger boundaries in rules.
*Verify:* more timestamp-tied files than the batch limit, including 250 files
through three 100-file batches in the fast unit regressions. The live
250-file acceptance scenario passed on `03d3393`; the owner accepted that
evidence and retired the slow integration test.

**SVC-23 (M4, amended M7B)** Rule and index work is bounded and resumable. A
rule run stops after the current file at the first files/bytes/duration limit
(defaults 100/1GB/30m, per rule), saves completed-batch progress, re-queries for
work and schedules the same deployment after `pause_between_runs` (30s), unless
retrigger is off or the rule disabled. An index run works for at most
`HELIOPUDDLE_INDEX_MAX_RUN_TIME` (15m, one setting for all projects), stops
after the current file and starts the next run at once while work remains; when
none does, the next run is the next scheduled one. The position is saved every
few seconds after the last settled file, so no run repeats another's work, also
after a killed process, and every run gets further. An index keeps its start
over all its runs and looks for removals only when everything was listed. A
storage location has at most one unfinished index, continued by one run at a
time: runs that come late, twice or meanwhile do nothing.
*Verify:* each limit of a rule run separately and combined; index runs that
stop after every file, between any two steps and after a crash, giving the same
result as a single run without reading a file twice; late-arriving work; no
premature removals.

**SVC-24 (M4)** Trigger is a successful no-op while a scheduled or pending
run exists (it has not selected its work yet; future runs the Prefect
scheduler created for the cron do not count). While only a running run
exists it queues exactly one follow-up incremental run, keyed to the running
run; otherwise it starts one. Racing triggers create at most one run. Committed file changes (upload/register/publish,
transfer publication, source deletion, expired-operation repair, accept,
metadata, un-ignore, index changes and latest flips) best-effort
trigger matching enabled rules; failures are logged, never fail the change.
*Verify:* post-commit notification and failure-isolation unit tests; racing
triggers and downstream rules after transfer/repair against real Prefect.

**SVC-25 (M4)** A rule runs only when enabled in both YAML and DB.
Disabling pauses its schedule, cancels future scheduled runs and prevents
retrigger; an active batch finishes. Enabling resumes the schedule.
Disabled manual submissions/triggers return `409 disabled`.
*Verify:* unit tests and external Prefect schedule/cancellation integration.

**SVC-06 (M5)** Reconcile is idempotent: with no external change in between,
a second run makes no changes (every C5 count is zero) and the store and DB
are identical before and after it, including when the rules are listed in an
order that needs more than one pass.
*Verify:* unit tests with `flow.fn`; integration test against real Prefect.

**SVC-26 (M5)** `reconcile(project, verify=False, rules=None)` runs the phases
in order with inline chains: an index of every active storage location,
the optional verify of every `available` copy (a mismatch becomes `unknown`),
then the enabled rules in full mode, limited to `rules` when given (unknown
names rejected, named disabled rules skipped and logged). The rule phase
repeats until a pass changes nothing, up to `reconcile.max_rule_passes`;
otherwise the run fails naming the rules still changing things. It holds
`hp_concurrency("reconcile:<p>")` and each batch's existing limits, and logs
per-phase and per-rule change counts.
*Verify:* unit tests: an order needing two passes, a non-converging pair,
corruption found only with verify, a subset leaving other rules' files alone.

**SVC-27 (M5)** Each project has one reconcile deployment,
`reconcile/reconcile-p<pid>-<project>`, with the optional cron from
`reconcile.schedule` and the configured `verify` and `rules` as parameters.
Deployment concurrency is 1 with `ENQUEUE`; duplicates are rejected and stale
reconcile deployments removed on start.
*Verify:* unit test of the built deployments; integration test of registration.

**SVC-28 (M5)** A rule pass inside reconcile continues past failed files:
each failure is recorded and the pass completes the remaining files and
rules, then the reconcile fails listing every failed file with its rule and
error. Failures reaching `reconcile.max_failures` (default 5) fail the run at
once. No further pass starts after any failure. A failed index or verify
batch, or an incomplete repair, fails the reconcile immediately.
*Verify:* unit tests with a locked file and with the failure limit reached.

**SVC-29 (M6A)** **Arrival time.** `file_storage_location.arrived_at` is set
when a copy is first recorded in a storage location (upload, register, index
add) and set again whenever a copy or move rule transfers the file into that
location, including a move onto identical content already there. The reset
bumps the copy's generation, so an operation selected before it (such as a
scheduled delete) is stale and does not run. Verify, re-index, accept,
overwrite and metadata or content-date changes leave it alone. After a one-off move into a location, a scheduled rule
on that location with `arrived: {older_than: 1d}` does not select the file
until a day has passed, in full and incremental runs.
*Verify:* unit tests per write path; a one-off move then scheduled-rule test
with a controlled clock.

**SVC-30 (M6A)** **Flow run logs.** Every significant system change made by a
flow or task emits at least one INFO record through Prefect's run logger, so
it is shipped to the Prefect API and visible in the flow-run log view at the
default level: a transfer (copy or move) naming the file and both storage
locations, a source copy deleted, a file deleted, a verification (hash ok at
INFO; mismatch or missing at WARNING), an upload completed, published or
repaired, an accepted copy, and an index run (progress once a minute and a
summary at the end of every run, never a line per unchanged file).
Anomalies are WARNING and failures ERROR. Service code outside a run (the API
calling a per-file task inline) falls back to the standard logger and never
raises. Records carry no credentials.
*Verify:* unit tests asserting the INFO records of a transfer, a delete, a
verify (ok and mismatch) and an index run (and none per unchanged file); a test
that the helper uses the standard logger outside a run and the Prefect run
logger inside one.

**SVC-31 (M7A)** **The index considers only selected files.** Index
runs drop listed files that are not selected (counted as
`excluded` in the run summary) and never descend into a directory that an
exclude covers or that no include could reach. Staging files are matched by
the path they stand for. A file that is not selected is never added, changed,
hashed or marked removed.
*Verify:* unit + integration: a tree with excluded types, hidden folders and
subfolders adopts only selected files; `.git` is not listed (spy on
`list_dir`); an orphan temp file next to an included file is swept.

**SVC-32 (M7A)** **Changed patterns prune the catalogue, never the store.**
At startup, a changed pattern hash drops the storage location's index progress
(not its copy observations) and the watermarks of rules into it, so an
index runs on start. Its first step hard-deletes the storage
location's copy rows whose paths are no longer selected, in bounded,
checkpointed pages under the storage-location lock. A file left with no copy
rows is deleted and its series' latest version is recomputed. Copies that are
owned or in transition are skipped and retried later. The applied hash is set
only when nothing was skipped. A warning counts the copies pruned and the
files removed entirely, and the run summary reports them as `pruned` (and
`skipped`). The store is untouched (every object is still there, same bytes
and mtime). Widening the patterns adopts the newly included files in the same
run.
*Verify:* unit + integration: narrow, rows gone, files on disk identical; a
file with a copy elsewhere keeps its file row; latest flips to the previous
version; an owned copy survives one run and is pruned by the next; widen,
re-adopted; an index started under old patterns does not advance progress; a
nightly index with unchanged patterns does not scan for pruning.

**SVC-33 (M7A)** **Rules never copy or move into a storage location that does
not select the file.** Rule selection and change notifications use the
destination's `PathSettings`: unselected files are not selected, counted,
retried or moved. A rule's continuation is invalidated by any change to its
destination's `paths`.
*Verify:* unit: copy and move rules into an excluding destination select only
matching files; a move leaves excluded files in the source; a limit of N
counts only selected files; a changed destination pattern makes the next run
full.

**SVC-34 (M7B)** **Indexing says what it is doing.** `index_progress` holds,
a few seconds old at most, the state of a storage location's index (never,
running, waiting for its next run, stalled, retrying, failed, finished), its step,
position, counts, runs, problems, flow run and error, and the result of the
last finished one. The API returns it with the schedules and the next time. An
unfinished index whose progress was not saved for 5 minutes is `stalled`. The
share done is estimated from the last whole index and omitted without one.
Problems of an index of everything stay open until the next one of everything,
whatever the recent index finds. Error texts are redacted (STO-16), and left out
for users who may not see the backend (AUTH-07).
*Verify:* unit tests of every state, the estimate, withheld errors, and
progress saved while one large file is read or verified and while folders
without files are listed.

**SVC-35 (M7B)** **Indexing gets past what fails.** A file, folder or repair
that fails is recorded with its path and reason (the first 100, and the total),
and the index goes on past it and completes; the next index tries it again. A
file that cannot be read is catalogued with an `unknown` copy that keeps the
reason, so it needs attention in the UI, until an index can read it. A run fails
if the storage location does not answer, checked after 10 failures in a row and
before saving a position past a failure, or if it is empty although hp knows
files there; then no file is flagged or recorded as gone. Prefect tries a failed
run again 3 times, 5 minutes apart, from the saved position; then the next
scheduled run continues. A storage location without known files may be empty.
Database statements are bounded whatever the number of files, and database
errors carry no parameters.
*Verify:* unit tests: unreadable files and folders, names that are not text, a
storage location that goes away before or midway, is not mounted, or is new; Postgres integration test marking 5,000 copies as seen.
