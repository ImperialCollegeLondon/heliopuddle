# Client requirements (`CLI`)

From M5A the client authenticates with a token, a username and password, or a
client id and secret ([AUTH-15](auth.md)); `user=` and `user_header` apply only
in `header` mode.
In `local` and `oidc` modes, backend connection details require
`hp-client-storage-read-write` on the project (or `hp-admin`). `add_file`,
`open` and `download` use direct fsspec access when permitted; otherwise they
transfer bytes through the API under writer/reader access without exposing
backend credentials. Metadata and run methods retain their roles.

**CLI-01 (M1)** `HelioPuddleClient(api_url, project, user=None, *,
user_header="X-Forwarded-User", http_client=None, timeout=300.0)` is a sync
client on `httpx.Client` (base URL `api_url`, e.g. `http://host:8080/api/v1`);
`http_client` accepts a pre-built `httpx.Client` instead (tests pass a
`fastapi.testclient.TestClient`). `project` may be `None` for project-agnostic
calls (`health()`, `list_projects()`, as used by the UI); project-scoped
methods then raise `ValueError`.
`add_file(local_path, path, storage_location=None, metadata=None)` checks that
`local_path` is a file, then fetches the storage-location config (URL and
resolved storage options) from `GET /projects/{p}/storage-locations/{name}`,
defaulting to the project's first storage location (the first name in
`GET /projects/{p}`, the same default the API uses). It hashes the local file
(md5, streamed) and follows the upload protocol in
[operations](../../design/operations.md) (CLI-08): reserve, write the returned
`write_path` with fsspec, or `PUT /uploads/{token}/content` for API-based
transfers, then complete. It returns a `FileRecord` (id, path,
size, hash, state, created_by, storage-location states). Because verification
is inline, the returned state is already `available` or `unknown`.
`get_file(id)` and `list_files(limit, offset)` return records;
`list_projects()`, `list_storage_locations()`, `get_storage_location(name=None)`
and `health()` (a `503` is returned, not raised) wrap the read endpoints. The
`user` argument is sent in the configured user header. A `404` raises
`NotFoundError`; any other `4xx`/`5xx` raises `HelioPuddleError(status_code,
detail)`.
*Verify:* unit test with the API in-process (`TestClient(create_api(ctx))` as
`http_client`) and a `file://` tmp storage location; integration test against
`server start`.

**CLI-04 (M1)** The client never touches the DB. It uses only HTTP to the API and
fsspec to the store. An import-linter contract forbids `heliopuddle.client`
importing `heliopuddle.server.database`, `heliopuddle.server.models` or
`sqlalchemy`. The contract runs as its own CI job (and in pre-commit), and a
violation fails CI.
*Verify:* `lint-imports` in CI; unit test that runs `add_file` in a separate
process, with database imports blocked, against the API served over HTTP; and
a unit test that importing `heliopuddle.client` loads no database module.

**CLI-07 (M3)** `trigger_index(storage_location=None, scope="all") -> RunInfo`
(flow run id and URL, and the deployment name) submits
`POST /projects/{p}/runs {kind: "index", ...}`. `accept_file(path_or_id,
storage_location=None) -> FileRecord` resolves a path to its live file, then
calls `POST /files/{id}/accept`; a `409` (copy not `unknown`) raises
`HelioPuddleError` with `status_code` 409.
*Verify:* unit tests against the in-process API (`trigger_index`, with run
submission mocked) and against a mock transport (`accept_file`).

**CLI-08 (M3)** The client follows the upload protocol ([operations](../../design/operations.md)): reserve
(`POST /projects/{p}/uploads`), write the returned `write_path`, renew during
long transfers, complete; it never writes before owning the path. While
writing, a background thread renews (`POST /uploads/{token}/renew`) every
third of the lease (the deadline minus the server's `Date`), at least 1 s
apart; a refused renew (`404`/`409`), or a deadline that passes while renews
fail, fails the write, which aborts without committing. Any failure after the
reservation (write, lost reservation, complete) releases it
(`DELETE /uploads/{token}`) and re-raises. A `409` with a `Retry-After`
header (the path is owned by another operation) raises `BusyError` (a
`HelioPuddleError` with `retry_after` in seconds, from delay seconds or an
HTTP date); nothing is written. Operations by id (`open`, `download`,
`accept_file`) fetch the record and raise `NotFoundError` if it belongs to
another project, before touching storage or calling accept; they need a
project (`ValueError` without one).
*Verify:* unit tests against a fake server (`httpx.MockTransport`): protocol
order with a spy; `unchanged` writes nothing; an overwrite writes only the
staging path; conflict and busy write nothing; write and complete failures
abort; a slow transfer is renewed; a lost reservation aborts the write and
commits nothing; cross-project ids rejected with no storage or accept call.

M4 amendment (R19): completion retries `503` with `Retry-After` at most three
times (four attempts total), keeping the lease renewed during delay-seconds
or HTTP-date waits, before aborting and raising.
Other errors are not retried.
*Verify:* retry-then-success, retry exhaustion and non-retryable errors.

**CLI-09 (M4)** HTTP-only methods `list_rules()`, `get_rule(name)`,
`run_rule(name, mode, dry_run)`, `run_once(spec)`, `enable_rule(name)`,
`disable_rule(name)`, `trigger_rule(name)` and
`set_rules_ignored(path_or_id, ignored)` expose the rule control surface.
Reads and enable/disable return `RuleRead` records, trigger returns
`RuleTriggerResult`, and both run methods return `RunInfo`. `run_once` accepts
a complete dict or `RuleSpec`. Ignore resolves paths and checks numeric IDs
against the bound project, returning the updated `FileRecord`.
`find` and `find_all` also accept `ignored_from_all_rules=None|True|False`.
Completion retries follow the CLI-08 amendment.

**CLI-10 (M5)** `reconcile(verify=False, rules=None) -> RunInfo` submits
`POST /projects/{p}/runs {kind: "reconcile", ...}`; a `409` (a reconcile is
already unfinished) or `422` raises `HelioPuddleError` with that status.
*Verify:* unit tests against the in-process API with run submission mocked.
*Verify:* in-process API and mock-transport tests.

**CLI-02 (M2, amended M6A)** `add_file(local_path, path, storage_location=None,
metadata=None, *, overwrite=False, content_date=None, version_number=None,
version_text=None)` hashes the local file, then reserves the path (CLI-08),
passing `content_date`, `metadata`, `overwrite` and the version override
(API-20). Giving both `version_number` and `version_text` raises `ValueError`
before any request. If a live file at `path` has the same hash and its copy in the
target storage location is `available`, the reservation answers `unchanged`:
the client makes no write to the store and no complete call, and returns the
existing record (`metadata` and `content_date` are then ignored). A same-hash
file with no `available` copy there is written and completed again, which
re-verifies it. `check(path, hash)` (`POST /projects/{p}/files/check`) stays
available but `add_file` does not use it.
*Verify:* spy on `StorageLocation.write` and on the complete call; the store
file's mtime is unchanged.

**CLI-03 (M2)** Queries and changes, all through the API:
`find(path=None, latest_only=False, state=None, storage_location=None,
content_date_from=None, content_date_to=None, include_deleted=False,
series_id=None, limit=100, offset=0, order="-created_at") -> FileList` (one
page of `GET /projects/{p}/files`; `path` is a glob);
`find_all(...)` (the same filters and `order`, plus `page_size=500`) iterates
every page lazily; `list_versions(path_or_series_id, include_deleted=False)
-> SeriesVersions` (newest version first); `latest(path) -> FileRead` (the
latest live version in the series containing `path`; `NotFoundError` if
none); `get_file_by_path(path)`; `remove_file(path_or_id) -> FileRead` (a path
is resolved to its live file, then `DELETE /files/{id}`; the final record has
a `deleting` copy if a store delete failed); and `update_metadata(file_id,
patch, replace=False) -> FileRead`. For `list_versions` and `latest`, a path
with no live file (for example a removed version) still identifies its series
through its deleted rows.
*Verify:* golden set of versioned files against the in-process API; removing
the latest version makes the previous one latest.

**CLI-05 (M2)** `add_file(..., overwrite=False)`: when the reservation is
refused for a conflicting hash it raises `ConflictError` (a
`HelioPuddleError` with `status_code` 409 and the existing record as
`.file`) without touching the store. With `overwrite=True` it reserves with
`overwrite=true`, writes the staging path the server returns, completes, and
the returned record has the new hash.
*Verify:* unit tests: the store is untouched on conflict; overwrite replaces
content and hash.

**CLI-06 (M2)** `open(path_or_id) -> BinaryIO` returns a binary file object
read directly from the store; `download(path_or_id, dest) -> Path` streams to
a temp file next to `dest` (an existing directory gets the file's name),
checks the md5 against the record, then moves it into place. On a mismatch it
removes the temp file, leaves `dest` untouched and raises `IntegrityError`
(with `.file`, `.expected` and `.actual`; not a `HelioPuddleError`, since the
API did not fail). Both use the storage-location config from the API and an
`available` copy, or during an overwrite the `overwriting` copy (which still
holds the original); with neither they raise `FileNotFoundError`.
*Verify:* unit tests, including tampered store content.

**CLI-11 (M6)** `search(q, projects=None, *, latest_only=False,
include_deleted=False, limit=20, offset=0) -> SearchResults` calls
`GET /search/files` (it is not scoped to the client's project);
`project_summary(project=None) -> ProjectSummary` calls
`GET /projects/{p}/summary` (default: the client's project); `find(state=...)`
accepts one state or a list of states, and `find`/`find_all` take
`deleted_only`. Errors raise `HelioPuddleError` with
the status.
*Verify:* unit tests against the in-process API.

**CLI-12 (M6)** `preview(path_or_id) -> FilePreview` calls
`GET /files/{id}/preview` (a path is resolved to its live file first).
*Verify:* unit tests against the in-process API.

**CLI-13 (M6, amended M6A)** `register_file(path, hash, size,
storage_location=None, metadata=None, *, content_date=None,
version_number=None, version_text=None) -> FileRecord` calls
`POST /projects/{p}/files` (API-01) for a file another tool has already
written to the store; the client reads and writes no content. The version
override follows API-20 and API-22 (both given: `ValueError` before any
request; a different version for a live path: `ConflictError`). A new path
returns the new record, the same hash the existing record (`metadata` and
`content_date` are then ignored); the record is verified inline (`available`,
or `unknown` when the object does not match). A different hash raises
`ConflictError` with the existing record, a busy path `BusyError`, an unknown
project or storage location `NotFoundError`.
*Verify:* unit tests against the in-process API.

**CLI-14 (M6, amended M6A)** **Test harness.** `heliopuddle.testing.FakeHelioPuddleClient`
is an in-memory drop-in for the client's file methods (`register_file`,
`add_file`, `get_file`, `get_file_by_path`, `check`, `find`, `find_all`,
`list_files`, `latest`, `remove_file`, `update_metadata`, `set_content_date`, `accept_file`,
`list_storage_locations`, `health`, `close`, and from M7 `sync_file` and
`sync_removed`, the same code as the client's, CLI-18) with the same signatures, records and errors as the real
client and API (e.g. `ConflictError` for an overwrite of a copy that is not
`available`). It needs only the core install. With a `store` directory it
verifies registrations against it, writes uploads to it and deletes removed
objects from it, and records each copy's last observation (size, mtime, hash)
as the server does: registering the same hash again re-verifies a copy that
is not `available` and adds a copy in another storage location; a delete
leaves an object that changed or was never observed in the store as
`unknown` (the file stays live), and a failed store delete leaves the copy
`deleting`. `health()` returns a `HealthResponse` with every part `ok`. Test
helpers: `calls`, `methods_called()`, `seed()` (checks the path, storage
location and live path before writing), `inject_busy()`, `inject_error()`,
`record_at()`, `live_paths()`, `reset_calls()`. A pytest plugin (entry point
`pytest11`) provides the fixtures `heliopuddle_fake` and `heliopuddle_store`.
Version overrides are stored and checked as by the server (both given,
a different version for a live path); without an override a file is
unversioned. Simplifications: one project, every path is its own series
(latest when it has an `available` copy), verification is immediate, only the first storage
location has a store (copies elsewhere are trusted), nothing is busy unless
injected. From M7 it takes `busy_retries` and `max_busy_wait` like the
client (CLI-17): an injected busy path, or a `BusyError` queued with
`inject_error()`, is tried again; the fake never sleeps, it appends each wait
to `busy_waits` instead.
*Verify:* contract scenarios run against the fake and against the real
client with the in-process API (unit) and with real `server start` processes
on SQLite and Postgres (integration); a test compares every shared method's
signature with the client's; unit tests of the helpers; the harness imports
with every server-only package blocked.

**CLI-15 (M6, amended M6A)** **File CLI.** `heliopuddle file add LOCAL [PATH]
[--recursive] [--overwrite] [--metadata JSON] [--content-date]
[--storage-location] [--version-number N | --version-text TEXT]`,
`file register PATH --hash --size [--metadata] [--content-date]
[--version-number N | --version-text TEXT]`,
`file list [GLOB] [--latest] [--deleted] [--limit]`, `file show`,
`file update`, `file download [--to DEST]` and `file remove [--yes]`.
`show`, `update`, `download` and `remove` choose files by id (positional
arguments; a number is always an id) or with `--path GLOB` (live files whose
path matches; a plain path matches that file) and `--name GLOB` (live files
whose file name, in any folder, matches); `show` and `download` need exactly
one match, `update` and `remove` take one or more ids and globs, and a glob
that matches nothing is an error. `file update` sets metadata keys
(`--set KEY=VALUE`, the value parsed as JSON if it can be, else a string),
removes them (`--unset KEY`), merges `--metadata JSON` or, with
`--replace-metadata`, replaces the metadata, and sets (`--content-date`) or
clears (`--clear-content-date`, API-19) the content date; a version is set
only by `add` and `register` (one file; giving both flags, a version with
a directory, or a value outside the API's range (API-20) exits 2 before any
request) and never changed (API-22). `file show` prints the
version (`v12` for a number, the text as is). `remove` lists the chosen files and
asks first (after reading any credentials, so `--password-stdin` takes the
first line of stdin); when a file is not fully deleted it exits 1 and says,
per copy state, whether the delete failed (`deleting`, which the index
retries) or changed content was kept (`unknown`, to review). Every command
takes `--project` (`HELIOPUDDLE_PROJECT`, default `default`), `--api-url` and
the same credentials as `heliopuddle user`, plus `--user` for `header` mode;
`file list` shows one state column per storage location (the active ones in
config order, plus an inactive one that still holds a listed copy), with `-`
where the file has no copy or its copy is deleted (a moved file shows `-` in
its source), and marks a deleted file `(deleted)` after its path; `add`,
`register`, `update` and `remove` print `ID`, the copies as
`location=state[,...]` (`-` when none is left) and the path. `--json` prints records. Exit codes: 0 success, 1 API error, conflict or no
match, 2 invalid options. It needs only the `cli` extra (`typer`), which
`server` and `all` include.
*Verify:* CLI tests against the in-process API.

**CLI-16 (M6)** `set_content_date(path_or_id, content_date) -> FileRecord`
calls `PATCH /files/{id}/content-date` (API-19); `None` goes back to the date
in the path, or none. An unknown or deleted file, or another project's id,
raises `NotFoundError`.
*Verify:* unit tests against the in-process API.

**CLI-17 (M7)** **Busy retries.** `HelioPuddleClient(..., busy_retries=0,
max_busy_wait=60)` sends a call again when the API answers `409` with
`Retry-After` (the path is owned by another operation and nothing was
changed, so the same request is safe to repeat), waiting the `Retry-After`
each time (1 s when it is not usable), at most `busy_retries` times; then
`BusyError` is raised as before (CLI-08). A wait longer than `max_busy_wait`
seconds is not taken: the server's `Retry-After` runs up to the owner's
deadline (the operation lease, 1 h by default), so `BusyError` is raised at
once. A parsed `Retry-After` is clamped to 0 .. one week, so a huge value never
overflows a wait. The default `busy_retries=0` keeps raising at once. Other
errors are never retried this way. Only requests that start an operation
are retried (reserve, register, remove, accept, metadata, content date and
the reads); requests made under an upload reservation the client holds
(`PUT /uploads/{token}/content`, renew, complete, abort) are not: a busy answer
there means the reservation was taken over, so the upload fails and is
aborted at once. A negative `busy_retries` raises
`ValueError` and a non-integer one (also a `bool`) `TypeError`; a negative,
infinite or NaN `max_busy_wait` raises `ValueError` and a non-number
`TypeError`.
*Verify:* tests against a mock transport at the client's dependency floors
(retry then success with the waits taken from `Retry-After`, exhaustion,
default, other errors not retried, a wait over `max_busy_wait` raised at once,
huge `Retry-After` values, invalid values refused, no retry of content,
complete or renew under a held reservation) and the fake with injected
busy paths and injected `BusyError`s.

**CLI-18 (M7)** **Keeping a path in step with a local file.**
`sync_file(local_path, path, storage_location=None, metadata=None, *,
in_place=False, content_date=None, current=<look up>, dry_run=False) ->
SyncResult` makes the live file at `path` hold `local_path`'s content. It
hashes the local file once (md5 and size, `file_digest(path)`, also exported;
an upload reuses that digest) and compares it with the live record (`current`
when the caller already has it, e.g. from `find_all`, or None for none;
otherwise looked up) and its copy in the storage location (`storage_location`,
else the project's first, the API's default, matched by name):

- no live file: `register_file` when `in_place` (the content is already at
  `path` in the storage location, e.g. a store the caller shares with hp),
  else `add_file`; a `ConflictError` (another writer added different content
  meanwhile) continues as a replace of that writer's record (`updated`), and
  identical content another writer added meanwhile is `unchanged` (or
  `metadata`). A `current` that is already deleted counts as no live file;
- the same hash and an `available` copy: only the metadata and the content
  date change;
- the same hash but a copy that is not `available` (`unknown`, `missing`,
  `pending`, `deleted`) or absent: the content is put there again,
  `register_file` when `in_place` (hp re-verifies the object), else
  `add_file` (the server reserves that copy again);
- a different hash and an `available` copy (or one an operation owns: the
  call is busy or repaired first): `add_file(..., overwrite=True)`;
- a different hash and an `unknown` copy: `accept_file` (the copy as the store
  holds it, which is how an `in_place` change hp has seen is taken), kept if
  the accepted hash is the local one, else overwritten as above;
- a different hash and a copy that can be neither overwritten nor accepted
  (`missing`, `deleted`, absent, or `unknown` with its object gone, `409` on
  accept): the file is removed and added again, unless it has a live copy in
  another storage location, which the remove would delete too; then
  `SyncError` (also in a dry run). An overwrite the server refuses is a
  `SyncError` too.

The record must then have the local hash and an `available` copy in the
storage location, or `SyncError` is raised with the record; `metadata`, when
given, replaces the record's metadata, and `content_date`, when given, is set.
`metadata` is sent and compared in the form the server keeps on a replace
(top-level `None` values dropped, JSON types: a tuple is a list), so a second
sync with the same metadata changes nothing.
`sync_removed(path, *, current=<look up>,
dry_run=False) -> SyncResult` removes a live file at `path`; nothing live is
`unchanged`, and a file still live after the delete (failed store delete, or
changed content kept as `unknown`) raises `SyncError`. A stale `current`
(already deleted, or removed by another writer meanwhile, `404`) makes it look
the path up again, so a file another writer has since added there is removed. `SyncResult` holds the
`action` (`SyncAction`: `added`, `updated`, `metadata`, `removed`,
`unchanged`) and the record. A dry run makes no change and returns the action
it would take. Both methods use the client's public file methods plus three
internal hooks the fake implements too (an upload with a known digest, a
register that tells whether it created the file, the default storage
location's name), so the fake has the same code (CLI-14), and busy paths
follow CLI-17.
*Verify:* contract scenarios run against the fake and the real client with the
in-process API (unit) and real `server start` processes (integration),
including same-hash copies that are not `available`, different-hash `unknown`
copies (object present or gone), a copy in another storage location, the
`ConflictError` race, identical content added meanwhile, stale `current`
records, metadata with `None` values and tuples, and a busy path; unit tests on the fake and the
in-process API with a `missing` copy; mock-transport tests at the dependency
floors that the local file is hashed once and the default storage location is
matched by name; a test of `file_digest`.

**CLI-19 (M7A)** **The client checks the paths before writing.**
`StorageLocationRead.paths` carries the block. `add_file`, `upload` and
`sync_file` refuse a path that the target storage location does not select
with a clear `ValueError`-derived error (`PathNotSelectedError`, naming the
storage location and the reason) before any byte is written, the same in the
test fake (`storage_paths`). This works at the client floors (DEP-18).
*Verify:* `tests/client`: a direct-access write to an excluded path leaves
nothing in the store; the fake behaves the same; floor run passes.

**CLI-20 (M8)** **File analysis in the client.** `get_file_analysis(path_or_id)`
returns a `FileAnalysis`, or None if the file was not analysed;
`project_analysis(data_from=None, data_to=None, all_time=False)`; `analysis_rows()`
and `set_analysis_rows(rows)`; `analyse_files(file_ids=None, path=None)`; and `find` and
`find_all` with `analysis`, `data_from` and `data_to`, and with a list of paths.
`FileAnalysis.gap_in_window(start, end)` tells whether a file lacks records in a
period. The test fake has the same methods, and `set_analysis` to give a file one
(CLI-14).
*Verify:* tests through the in-process API; the contract tests on the fake and
the real client.
