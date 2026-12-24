# Indexing

Indexing keeps the DB in step with what is actually in each storage location.
It is how existing folders and buckets are adopted and how changes made
directly in the store are picked up.

## In short

An **index** looks at every file of a storage location once: it lists the
store, compares size and modification time with the DB, reads (hashes) only
what is new or changed, and records files that are gone. There is one kind of
index. Its **scope** says where it looks:

| Scope | Looks at | Use |
|---|---|---|
| `all` | the whole storage location | the normal index |
| `recent` | the folders of `index.recent` only | large stores with folders per date, where new files should appear sooner than listing everything allows |

An index takes as many **runs** as it needs. A run works for at most
`HELIOPUDDLE_INDEX_MAX_RUN_TIME` (default `15m`, one setting for every
project), then stops after the file it is on. If work remains, the next run
starts at once and continues there. If none remains, the next run is the next
scheduled one. An index that finds nothing changed only lists the store, so it
is cheap to run often.

What it is doing is on the storage location's page
([what people see](#what-people-see-svc-34)).

## Configuration

```yaml
index:
  schedule: "0 3 * * *"               # cron (UTC); omit for on demand only
  recent:                             # optional: also index recent folders
    folders: ["science/{date:%Y/%m/%d}"]
    lookback: 2d                      # how many days back to expand
    schedule: "*/10 * * * *"
  settle_time: 60s                    # leave files modified more recently
  reverify_after: 1h                  # re-check copies left pending or deleting
```

All keys are optional and validated at startup (DEP-07). Each `folders`
template is formatted once at load time (format syntax and strftime, DEP-12):
an unmatched brace, a placeholder other than `{date:<strftime>}`, or a
template that would expand to an absolute path or outside the storage location
stops startup with the file and field named. The settings of releases up to
0.3 (`full_schedule`, `incremental_*`, `batch`, `batch_size`, `retrigger`,
`pause_between_runs`, `lock_timeout`) stop startup with a message that names
what to use instead.

## The steps of an index

The flow `index_storage_location(project, storage_location, scope="all", continues=None)`
(`services/index.py`) works through these steps. The current one, and the
position in it, are saved in [`index_progress`](data-model.md#index_progress-m3).

| Step | What | Position |
|---|---|---|
| `prune` | drops copies the file patterns no longer select ([below](#prune-step-pattern-changes)) | copy id |
| `files` | lists the store and compares every file with the DB ([diff rules](#diff-rules)); settles orphaned `*.hp-tmp` files ([orphan sweep](operations.md#orphan-sweep)) | the last path handled |
| `expired` | repairs operations whose lease ran out | copy id |
| `removals` | records copies that were not listed and are gone | copy id |
| `pending` | verifies copies left `pending` too long | copy id |
| `deleting` | retries deletes left `deleting` too long | copy id |

A `recent` index does the same. It lists only the recent folders and looks for
removals only below them. Each template is expanded for every UTC day from the
start of the index back to `lookback` (`science/2026/10/28`,
`science/2026/10/27`, ...). Folders that do not exist are ignored, duplicates
and folders inside another one are dropped, and a template without
`{date:...}` is listed as is.

### Runs and their position (SVC-23)

- **One unfinished index per storage location, continued by one run at a
  time.** A run hands it to the next one with the parameter `continues`, which
  names the index and the runs it had. If another run took over meanwhile, the
  next run has nothing to do. Every other run (scheduled or on demand) returns
  at once while the index is going on, and continues it if it was interrupted.
  A run asked for `all` replaces an unfinished `recent` index, which it
  includes. A run asked for `recent` counts an `all` index as its own.
- **The position is saved every 5 seconds** and after every page of 500 files,
  always after the last file that is settled. It is saved while a large file
  is hashed too. At most a few seconds of work are ever repeated, also after a
  killed process.
- **A follow-up goes straight to its position.** `list_files(after=...)` does
  not list folders that lie wholly before it, so continuing costs a few folder
  listings, not a walk of the whole store. The position is a place in the
  listing order, so it works when the file itself has gone.
- **Every run gets further.** The time limit is only looked at once an item
  was handled, so a file that takes longer than the limit is finished.
- **The next run starts after the storage location is free**
  (`run_deployment` with an idempotency key per index and run number, so a
  retried run starts one successor). If it cannot be submitted, that is
  logged, and the next scheduled run or start continues.
- **An interrupted index is continued on start** ([below](#deployments)).
- A file that appears behind the position is found by the next index. The
  listing is not walked twice.

The run holds `hp_concurrency("storage-location:<project>:<storage_location>")`,
which copies into and out of the storage location hold too. A run that did
nothing says why in `nothing_to_do`:

| Value | Why | Then |
|---|---|---|
| `busy` | this index is going on, or waits to be tried again | nothing: it is being done |
| `in use` | something else had the storage location for a minute | one run tries again in 5 minutes, however many were turned away (the idempotency key is per 5 minutes) |
| `done` | another run did it while this one waited | nothing |

A run waits no longer than a minute because a waiting run takes one of the few
places for running flows. Prefect frees the place of a killed run after 5
minutes, so the run that tries again gets it.

Every write of the position checks, under a row lock, that the storage
location is still the one the run started on: its identity
(`storage_identity(url, project_subfolder, patterns_hash)`) and its
`resolved_root` (a block's base path can move without the URL changing,
STO-19). An old run can never bring back progress that a changed URL or
pattern reset: it fails with a clear message.

### Files that fail (SVC-35)

A file or folder that cannot be listed, read or recorded is a **problem**: its
path and reason are saved (the first 100, with a total), it is logged as a
warning, and the index goes on past it. The run completes: a file nobody may
read must not stop the others, nor turn every run red.

A file whose content cannot be read is also catalogued, so that people find it
under "Needs attention" with the other `unknown` copies: its copy becomes
`unknown` and keeps the reason in `file_storage_location.problem`. A new one has
an empty hash until it is read. Every index tries such a copy again, although its
size and time are the same, and what it then reads settles it by the
[diff rules](#diff-rules). The reason holds no backend text, which could name a
host. Folders, and files whose name is not valid UTF-8 or not a valid path, have
no place in the catalogue: they are problems of the index only.

A copy that was listed counts as seen even if reading it failed, and nothing
below a folder that could not be listed is taken for removed without its own
check in the store.

### A storage location that is away (SVC-35)

The storage location is unavailable if it cannot be opened, or its root cannot
be listed. That is checked when a run starts, after 10 items in a row failed,
and before a position is saved past failed items. The position then stays before
the first of those failures, so they are neither skipped, counted nor flagged.

An **empty** store in which hp knows files looks the same as a directory on
which nothing is mounted. The run fails with `StorageEmptyError`, both when it
starts and before it records any file as gone. If the store really was emptied,
putting any file in it is enough to index it. A storage location in which hp
knows no files may be empty, or not exist yet.

Whatever makes a run fail, Prefect tries it again 3 times, 5 minutes apart (the
flow's `retries`), from the saved position; the state is `retrying`. After that
the run is failed in Prefect too, and the next scheduled run continues.
Meanwhile the other runs of the storage location return at once, so an outage
occupies one place.

Statements are bounded whatever the size of the store: files are looked up 500
at a time, and copies are marked as seen at most 500 per statement. Database
errors carry no parameters (`hide_parameters`), so a failure logs a line, not
the whole page of files.

### Which files are looked at (SVC-31)

Listed files are filtered by the storage location's `PathSettings`. A file
that is not selected is counted as `excluded` and never added, changed, hashed
or marked removed. A directory that an exclude glob covers is never descended
into (so `**/.git` costs nothing), nor is one that no include glob could match
below (`PathSettings.may_contain`). Temp files (`*.hp-tmp`) are matched by the
path they stand for, so orphan sweeping still works next to included files.
The removal step judges a copy by the patterns alone
(`PathSettings.patterns_only`), not by `project_subfolder`: a copy left outside
a changed subfolder is found gone by its own reset (SVC-12).

### After a change

Committed changes trigger the matching rules, best effort, each time the
position is saved: `rule_control.notify_file_changes(ctx, project, file_ids)`
gets the changed files and the files of their series whose latest flag moved,
without restricting the source storage location. Unchanged files notify
nothing. A failure to notify is logged and never fails the index. Indexing
goes on tracking files marked ignored from rules.

### Prune step (pattern changes)

An index starts with a prune (`index_finish.prune`, DB functions in
`models/index/prune.py`), which does something only when
`storage_location.file_patterns_hash != patterns_applied_hash`. It reads the
storage location's copy rows in keyset pages and, for each copy whose path the
patterns no longer select (judged by `include` and `exclude` only, not by
`project_subfolder`):

- **hard-deletes the copy row** (SVC-32, [data model](data-model.md));
- deletes a `file` row left with no copy rows at all, soft-deleted history
  rows included, and recomputes the series' latest version under the series
  lock (an empty series loses its `latest_file_id`);
- skips a copy that is owned (live token) or `pending`, `overwriting` or
  `deleting`, counted as `skipped`; the next index tries again, after the
  usual repair of expired operations. Each prune is one guarded write
  transaction (generation checked, series locked, as removals are). A copy
  that another copy names as its `move_destination_id` (a move whose source
  delete is still to be retried) is skipped the same way, so the retried
  delete can still re-check it.

The position is `<last copy id>/<skipped so far>`, so a skip in an earlier run
still keeps the applied hash unset.

`patterns_applied_hash` is set to the configured hash, under a row lock and
only while `file_patterns_hash` still equals it, when the step completes with
nothing skipped. A new storage location starts with its patterns applied (it
has no copies to prune), so it never shows a pending prune. A warning in the
log gives the counts: copies pruned and files removed from the catalogue
entirely. The store is never touched, so a file removed entirely stays on
disk; if the patterns are widened later it is adopted again as a new file,
without its old metadata, `content_date` or `created_by`. The same index then
lists and adopts anything newly included, so one index covers narrowing and
widening.

### Invariants

- **Ownership:** copies owned by another operation (a token whose deadline
  has not passed, see [operations](operations.md)) are skipped, whatever their
  state, as are `overwriting` and `deleting` copies; `*.hp-tmp` objects are
  skipped when an operation owns the path and otherwise swept. Copies with a
  token are never removal candidates.
- **One observation per object:** stat (it must match the listing) → hash →
  stat; if size or mtime changed meanwhile, or the object is gone, it is
  skipped until the next index. A backend md5 reported by the listing itself
  is one observation with the listed size and mtime. Size, mtime and hash
  stored on a copy always describe the same observation. Every change is
  applied with the copy's expected `generation` (through the guarded-transition
  helper); every state or hash change increments it.
- **Streaming:** listing walks one directory at a time (`fs.ls(detail=True)`
  per directory; `fs.walk` is not used because it silently omits
  subdirectories it fails to list). It never builds the whole tree in memory
  or sorts it: the files of a directory, then its subdirectories, are visited
  in name order. A directory that vanishes meanwhile is skipped.
- **Removals are checked twice:** a page of 200 candidates is looked up in the
  store, then the root is checked once more, and only then are they recorded.
  Not found, a folder or a link at the path, and a file where a folder was, all
  mean gone.
- **Removal detection is set-free:** listed copies get `last_seen_at` = the
  start of the index (its first run). After the listing, copies of that
  storage location with an older (or no) `last_seen_at`, not changed since the
  index started and without a token, are read in keyset pages. Each is looked
  up in the store first: only "not found" counts as gone, any other error is a
  problem, and one that exists after all is skipped.

## Diff rules

For each listed file, compared with its copy in this storage location:

| Situation | `accept_external_changes: true` | `false` |
|---|---|---|
| new (no live file at the path) | add: version from path rules, md5, copy `available` | add file with copy `unknown` |
| live file exists, no copy here | add copy, hashed; same hash → `available`, else `unknown` | copy `unknown` |
| same size and mtime | update `last_seen_at` | same |
| size or mtime changed | re-hash; hash changed → update file hash/size, copy `available` | copy `unknown` |
| in DB, not in store | copy `deleted`; soft-delete the file if no live copies remain | copy `missing` |

Details:

- "No copy here" includes a copy in state `deleted` (the row is reused).
- A `missing` copy that is listed again is treated like a changed one.
- A `pending` copy without a token that was never observed in this root (no
  `mtime`, no `last_seen_at`: what a storage URL change leaves, see
  [operations](operations.md)) is re-checked whenever it is listed: the
  object is read and compared with the file's hash and size (match →
  `available`, else `unknown`), in accepting and non-accepting storage
  locations alike. Counted as `reverified`. When the
  index does not list it, it is gone as above (`deleted`/`missing`).
- Other `pending` copies, and `overwriting` and `deleting` copies, are never
  diffed (skipped); the repair steps settle them (below).
- New files are hashed in both modes, so the file row has a hash (a client
  adding the same content later then matches it).
- A new file whose version rule extracts an invalid version (DEP-12), or a
  version of the other kind than its series holds (API-21), is recorded as
  unversioned in its literal-path series with an `unknown` copy (never
  latest); the reason is logged as a warning and the index goes on. A copy recorded as
  `unknown` keeps the listed size and mtime (but no hash), so an unchanged
  unknown copy is not re-reported by the next index.
- When accepting a changed hash, the file's other `pending`, `available` or
  `missing` copies become `unknown`, as for an overwrite.
- A path that is not a valid relative path (e.g. contains `..` segments) is a
  problem of the index.

Files written by the indexer get `created_by`/`updated_by` =
`heliopuddle:index`. Files never become latest unless they have a `pending` or
`available` copy (see [versioning](versioning.md)), so unknown files are
visible but never latest. An operator can accept any `unknown` copy (see
[operations](operations.md)).

Skipped:

- `*.hp-tmp` files that an operation owns, or that are inside the settle
  time (the others are orphans and swept);
- files modified within `settle_time` (picked up by the next index; avoids racing a
  client that has written a file but not registered it yet). A time further in the
  future than that is a wrong clock's, and is not waited for;
- copies owned by an operation, `overwriting` and `deleting` copies, and
  token-less `pending` copies already observed (repaired once older than
  `reverify_after`).

## Hashing

md5, computed by hp. Where the listing reports a backend md5 for an object
(see [storage](storage.md)), the indexer uses it instead of reading the object;
otherwise it streams and hashes the object. Verify and accept always read.

## Repair

- Expired operations (a token whose `op_deadline` has passed) → the
  operation's own repair (`repair_expired`, see "Expiry and repair" in
  [operations](operations.md)); counted as `repaired`.
- Token-less `pending` copies older than `reverify_after` → `verify_file`,
  counted as `reverified`.
- Token-less `deleting` copies older than `reverify_after` → `delete_file`
  (with `updated_by` = `heliopuddle:index`), counted as `reverified` when the
  file is deleted.

"Older" is by the copy's `updated_at`. A repair that crashes or does not
complete (a delete still `deleting`, a copy that still awaits verification) is
a problem like any other: counted as `failed`, and tried again by the next
index.

## What people see (SVC-34)

`index_progress` is the one place that says what indexing is doing. It is
written each time the position is saved, so it is a few seconds old at most.
`GET /projects/{p}/storage-locations[/{name}]` returns it as `index`
(`IndexStatus`, built by `services/index_status.py`), and the storage pages show
it and refresh themselves ([ui](ui.md)):

| State | Meaning |
|---|---|
| `never` | not indexed yet |
| `running` | a run is working |
| `waiting` | the last run reached its time limit; the next one continues |
| `stalled` | nothing saved for 5 minutes although the index is unfinished: the run was killed, or its successor never started |
| `retrying` | the last run failed, with its error; Prefect tries it again within 5 minutes |
| `failed` | the last run failed, also when tried again; the next one continues |
| `finished` | nothing is under way |

With it come the step, the position, the counts so far, the runs, the problems,
the flow run and its link, the last finished index (when, how long, counts,
problems), and the schedules with the next time. `percent` compares the files
checked with those of the last whole index; it is null for the first index,
which has nothing to compare with. Error texts can name the backend, so a user
who may not see the URL (AUTH-07) gets the paths and counts without them.

The "Needs attention" lists of the home and overview pages name a storage
location whose index failed, stalled or has problems, next to its `unknown` and
`missing` copies (`index_state` and `index_problems` of the project summary).

In Prefect, a run is named `index-<project>-<storage location>-<scope>`, logs
a progress line a minute, and publishes the summary as a markdown artifact
with key `index-<project>-<storage location>` (lower-cased; characters other
than letters, digits and `-` become `-`). There are no tasks per file.

The counts add up over all runs of an index:

| Count | Meaning |
|---|---|
| `listed` | files found in the store that the storage location holds |
| `added` | new files, and new copies of known files |
| `changed` | files whose accepted content (hash) changed |
| `removed` | copies found gone and marked `deleted` |
| `missing` | copies found gone and marked `missing` |
| `unknown` | copies newly recorded as `unknown` |
| `failed` | files, folders and repairs that failed ([above](#files-that-fail-svc-35)) |
| `skipped` | left for the next index: files inside the settle time, owned, `pending`, `overwriting` and `deleting` copies (also by the prune), temp files not to be swept, files that changed while being read, removal candidates found after all |
| `excluded` | listed files that `paths` does not select (SVC-31) |
| `pruned` | copies dropped because the patterns no longer select them (SVC-32) |
| `swept` | orphaned `*.hp-tmp` staging and backup files removed, or restored from a backup |
| `reverified` | `pending` copies re-checked, and stale `deleting` copies deleted |
| `repaired` | expired operations repaired |
| `hashed_bytes` | content bytes read for hashing, including reads whose observation was discarded |

## Deployments

hp serves **one** deployment, `index_storage_location/index-storage-location`.
Each active storage location has a schedule on it for `index.schedule` (scope
`all`) and for `index.recent.schedule` (scope `recent`), which carries the
parameters. Its slug is `p<project id>-sl<storage location
id>-<project>-<storage location>-<scope>`: the ids make it unique (SVC-13).
Storage locations are indexed side by side; the
`storage-location:<project>:<sl>` limit keeps each to one run at a time.

On start hp deletes the per-storage-location deployments of earlier releases
and the schedules that are no longer in config. A schedule paused in Prefect
stays paused, and so does the whole deployment. Once the deployment is served, it submits a run (tag
`heliopuddle-index-on-start`, idempotency key `index-sl<sl id>-g<n>`) for each
active storage location that

- was never fully indexed: this adopts an existing folder or bucket without
  any client; or
- has an unfinished index, for example because the server was restarted.

A changed `paths.include` or `paths.exclude` also triggers it: config sync
compares the pattern hash with `storage_location.file_patterns_hash` and, on a
change, drops `index_progress` but not the copy observations, and the
watermarks of rules into the storage location. The index then prunes first and
adopts afterwards. A block-configured storage location whose resolved root
moves while serving (STO-19) gets a run at once, submitted by the process that
noticed the move. Details in
[deployment](deployment.md#index-deployment-m3-svc-09).

On demand: `POST /projects/{p}/runs {kind: "index", storage_location, scope}`,
the client's `trigger_index`, or "Index now" in the UI. A
[reconcile](rules.md#reconcile-m5) indexes every storage location as its first
phase inside its own flow run (`index_to_the_end`), in the same runs of
limited time, and fails if any file failed. It takes an unfinished index over,
then does one of its own, so it sees every file that was there when it was asked.

## Code layout

All in `server/services/`: `index.py` (the flow, its steps and the next run),
`index_run.py` (what the steps share: time limit, position, problems),
`index_files.py` (the `files` step), `index_diff.py` (observe one object and
apply one guarded change), `index_finish.py` (the other steps),
`index_sweep.py` (temp files), `index_status.py` (progress as people see it),
`index_models.py` (summary) and `index_names.py`. The DB side is
`server/models/index/`.
