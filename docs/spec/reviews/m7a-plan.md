# M7A plan: storage location file patterns

Status: **in review** (draft, not yet approved).

## Goal

A storage location can consider only a subset of its files. Two optional
glob lists, `include` and `exclude`, say which project paths belong to it.
The index ignores files that do not match. The API refuses new copies at
paths that do not match. When the patterns change, the catalogue drops the
records that no longer match, and nothing in the store is touched. With no
patterns, a storage location behaves as it does today.

```yaml
storage_locations:
  - name: primary
    url: file:///data/primary
    exclude: ["**/.*", "**/__pycache__"]   # hidden files and folders (.git too)
  - name: archive
    url: s3://bucket/archive
    include: ["science", "calibration"]    # only these two top-level folders
    exclude: ["**/*.tmp"]
  - name: cdf-only
    url: file:///data/cdf
    include: ["**/*.cdf"]                   # only one file type
```

## Review decisions

| # | Topic | Decision |
|---|---|---|
| P1 | Shape | `include` and `exclude` keys directly on a storage location. Omitted means everything. An explicit `include: []` stops startup (it would exclude every file). `exclude` overrides `include` |
| P2 | Syntax | hp's own globs, the same matcher as rule `match` globs (`heliopuddle.globs.glob_match_tree`): anchored at the project root, `*` and `?` stay within one folder, `**/` crosses folders, and a glob naming a folder covers everything below it, as in `.gitignore`. Case-sensitive. Invalid or over-long globs stop startup (DEP-07) |
| P3 | Which path | The **project path**, the same path rules, the API and the UI use. With `path_prefix: upload_mirror`, write `upload_mirror/**/*.csv` or `**/*.csv`. The prefix mapping stays inside `StorageLocation` (STO-23) |
| P4 | Pruned records | Hard delete. The copy row in that storage location goes. A file left with no copy rows at all goes too (its soft-deleted history rows included), the series' latest version is recomputed, and an empty series loses its `latest_file_id`. Nothing in any store is touched |
| P5 | Last copy | Pruned like any other copy, with a warning that gives the count of files removed from the catalogue entirely. They stay on disk. If the patterns are widened later, the index adopts them again as new files, without their old metadata, `content_date` or `created_by` (documented) |
| P6 | When pruning runs | Patterns are config, so a change takes effect at restart. Config sync compares a hash of the normalised patterns with `storage_location.file_patterns_hash`; on a change it drops index progress, but not copy observations, so the existing adoption run (SVC-18) submits an `index_full`. That run's first phase prunes in bounded, checkpointed keyset pages under the storage-location lock, then lists and adopts anything newly included. One run covers both narrowing and widening, and no new flow is needed |
| P7 | Applied hash | `storage_location.patterns_applied_hash` records the patterns the catalogue has been pruned to. It is set only when a prune phase completes with nothing skipped, so a nightly full index does not rescan every copy row. Index identity (URL + `path_prefix`) also includes the pattern hash, so an index started under old patterns stops cleanly |
| P8 | Owned copies | A copy with a live token, or in `pending`, `overwriting` or `deleting` state, is not pruned in that pass. It is counted as `skipped`, and the applied hash is not set, so the next full index tries again (after the usual repair of expired operations) |
| P9 | Index listing | A listed file that does not match is dropped before batching and counted as `excluded`. A directory that an exclude glob covers is never descended into (so `**/.git` costs nothing). A directory that no include glob could match below (using `literal_prefix`) is skipped too. `*.hp-tmp` staging files are matched by the path they stand for, so orphan sweeping still works |
| P10 | API | Register, upload reserve and any other call that creates or overwrites a copy at a path refuse a non-matching path with `422`, before anything is written (`require_covered` is extended). Reads, deletes and metadata edits of existing records still work until they are pruned |
| P11 | Rules | Copy and move rules never select a file that the destination's patterns exclude, in the same way as `path_prefix`'s `within`: SQL narrows by literal prefix where it can, Python applies the exact globs, and limits count only selected files. A move leaves the file in its source. Change triggers (`rule_notify`) use the same selection. A rule's saved continuation hashes the destination's patterns, and a pattern change drops the watermark of every rule into that storage location, so its next run is full |
| P12 | Clients | The storage-location record exposes `include` and `exclude`. Before writing, the client checks them with `heliopuddle.globs` (pure code, safe for the client and under the DEP-18 floors) and fails with a clear error. An older client with direct access writes first, then gets the `422`; the object it leaves is ignored by hp by design. `direct_access` is unchanged |
| P13 | Version | `0.2.0` → `0.3.0` |

## Requirements

New:

| ID | Requirement | Verified by |
|---|---|---|
| **STO-26 (M7A)** | **A storage location can be limited by file patterns.** `include` and `exclude` are optional lists of hp globs matched against the project path with folder matching (`glob_match_tree`). A path belongs to the storage location if (`include` is omitted or some include glob matches) and no exclude glob matches. Omitted lists mean every path. `include: []`, an invalid glob or one over `MAX_GLOB_LENGTH` stops startup, naming the file and field. `StorageLocation.selects(path)` answers this for every backend | unit: matcher truth table (file types, hidden files, `.git`, subfolders, exclude beats include, `path_prefix` paths, temp names); config load errors |
| **SVC-31 (M7A)** | **The index considers only matching files.** Full and incremental index runs drop listed files that do not match (counted as `excluded`) and never descend into a directory that an exclude covers or that no include could reach. Staging files are matched by the path they stand for. A file that does not match is never added, changed, hashed or marked removed | unit + integration: a tree with excluded types, hidden folders and subfolders adopts only matching files; `.git` is not listed (spy on `list_dir`); an orphan temp file next to an included file is swept |
| **SVC-32 (M7A)** | **Changed patterns prune the catalogue, never the store.** At startup, a changed pattern hash drops the storage location's index progress (not its copy observations) and the watermarks of rules into it, so an adoption `index_full` runs. Its first phase hard-deletes the storage location's copy rows whose paths no longer match, in bounded, checkpointed pages under the storage-location lock. A file left with no copy rows is deleted and its series' latest version is recomputed. Copies that are owned or in transition are skipped and retried later. The applied hash is set only when nothing was skipped. A warning counts the copies pruned and the files removed entirely. The store is untouched (every object is still there, same bytes and mtime). Widening the patterns adopts the newly included files in the same run | unit + integration: narrow → rows gone, files on disk identical; a file with a copy elsewhere keeps its file row; latest flips to the previous version; an owned copy survives one run and is pruned by the next; widen → re-adopted; an index started under old patterns does not advance progress; a nightly full index with unchanged patterns does not scan for pruning |
| **API-25 (M7A)** | **The API refuses copies at excluded paths.** Register, upload reserve and overwrite refuse a path that the target storage location's patterns exclude with `422` (`loc: body.path`, the storage location and the failing rule named) before anything is written or reserved. The storage-location record and detail include `include` and `exclude` | API tests for each call: 422 and no row, no object, no reservation; matching paths are unchanged; the record shows the lists |
| **SVC-33 (M7A)** | **Rules never copy or move into a storage location that excludes the file.** Rule selection and change notifications skip files that the destination's patterns exclude: they are not selected, counted, retried or moved. A rule's continuation is invalidated by a change to its destination's patterns | unit: copy and move rules into an excluding destination select only matching files; a move leaves excluded files in the source; a limit of N counts only selected files; a changed destination pattern makes the next run full |
| **CLI-19 (M7A)** | **The client checks patterns before writing.** `StorageLocationRead` carries `include` and `exclude` (empty when absent). `add_file`, `upload` and `sync_file` refuse a path that the target storage location excludes with a clear `ValueError`-derived error before any byte is written, the same in the test fake. This works at the client floors (DEP-18) | `tests/client`: a direct-access write to an excluded path leaves nothing in the store; the fake behaves the same; floor run passes |
| **UI-16 (M7A)** | **The storage page shows the patterns.** Each storage location shows its include and exclude globs (or "all files"), and a pruning in progress or not yet applied is shown as a note until the applied hash matches | UI test + e2e screenshot |
| **DB-09 (M7A)** | **Pattern hashes are stored.** Migration `0005` adds `storage_location.file_patterns_hash` (the configured hash) and `patterns_applied_hash`, both `''` for existing rows, meaning no patterns. Upgrading a database with no patterns configured triggers no pruning or adoption | migration up/down test; upgrade test with no patterns → no adoption run |

Amended: **DEP-07** (config validation covers the new keys), **STO-23** (index
identity includes the pattern hash), **SVC-09** (the run summary gains
`excluded` and `pruned`).

Every earlier requirement stays green.

## Docs to update (docs-first commit)

- `docs/spec/features.md`: add M7A (scope, out of scope, e2e checks, these
  decisions), mark M7 **done**, add M7A to the table.
- `docs/spec/requirements/{storage,services,api,client,ui,db,deploy}.md`: the
  rows above.
- `docs/design/storage.md`: a new "File patterns" section after `path_prefix`.
- `docs/design/indexing.md`: filtering and pruning of the listing, the prune
  phase, and the `excluded`/`pruned` counts.
- `docs/design/rules.md`: destination patterns in selection.
- `docs/design/data-model.md`: the two columns and the hard-delete rule.
- `docs/site`: the storage-location config page (with the three examples),
  the indexing page, and a note on re-adoption losing metadata.
- `pyproject.toml`: `version = "0.3.0"`, `milestone = "M7A"`.

## Build order (test-first, one agent per slice)

1. **Matcher and config** (STO-26, DEP-07): `storage/patterns.py` (a pure
   `FilePatterns` with `selects`, `may_contain_dir` and a stable `hash`),
   config fields and validation, and `StorageLocation.selects`.
2. **DB** (DB-09): migration 0005, sync of the hashes, reset on change.
3. **Index** (SVC-31, SVC-32): listing filter and directory pruning, the
   prune phase in `index_finish`/`index_run` with a checkpoint, the identity
   change and the summary counts.
4. **API and client** (API-25, CLI-19): `require_covered` → `require_selected`,
   schema fields, client pre-check and fake.
5. **Rules** (SVC-33): selection, notify and the continuation hash.
6. **UI** (UI-16) and `docs/site`.
7. **Verify**: unit + integration, coverage ≥ 90%, the REQ matrix, the
   checks below, `uv lock --upgrade` + `check_deps`, then a PR to `main`.

## End-to-end checks

1. `server start` on a folder with `.git/`, hidden files, `*.tmp` and two
   subfolders, with `exclude: ["**/.*", "**/*.tmp"]` and `include: [science]`:
   only `science/` files that are not hidden appear in the UI.
2. Narrow the patterns and restart: the adoption run prunes, the UI and API
   no longer show those files, and `find`/`md5sum` of the folder is
   identical before and after.
3. Widen the patterns again: the files come back as new files.
4. `hp add` of an excluded path fails before writing; `curl` register returns
   `422`.
5. A copy rule from primary into a `*.cdf`-only archive copies only `.cdf`
   files.
6. Docker image and the Prefect runs show the new summary counts.

## Out of scope

- Patterns changed at runtime without a restart (config stays read-only).
- Project-wide default patterns (YAML anchors cover repetition).
- Case-insensitive matching, negated globs (`!`) and character classes.
- Any change to objects in a store because of patterns.
