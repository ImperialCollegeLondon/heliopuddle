# M7A plan: storage location paths (project subfolder and file patterns)

Status: **approved**.

## Goal

A storage location can consider only a subset of its files. A new `paths`
block on each storage location holds everything about which project paths
it holds and where they live:

- `project_subfolder`: the existing `path_prefix` (STO-23), renamed and
  moved here with the same behaviour: the root holds one project folder
  (`upload_mirror/x.csv` is stored at `<root>/x.csv`).
- `include` and `exclude`: optional glob lists. Excludes override includes.

The index ignores files that do not match. The API refuses new copies at
paths that do not match. When the patterns change, the catalogue drops the
records that no longer match, and nothing in the store is touched. With no
`paths` block, a storage location behaves as it does today.

```yaml
storage_locations:
  - name: primary
    url: file:///data/primary
    paths:
      exclude: ["**/.*", "**/__pycache__"]   # hidden files and folders (.git too)
  - name: archive
    url: s3://bucket/archive
    paths:
      include: ["science", "calibration"]    # only these two top-level folders
      exclude: ["**/*.tmp"]
  - name: mirror
    url: rclone://box/mirror
    paths:
      project_subfolder: upload_mirror       # root holds upload_mirror/ (was path_prefix)
      include: ["upload_mirror/**/*.cdf"]    # and only its .cdf files
```

hp is not live yet, so the top-level `path_prefix` key is removed outright
(no alias, no deprecation): configs, examples, docs and tests are updated.

## Review decisions

| # | Topic | Decision |
|---|---|---|
| P1 | Shape | One optional `paths` block per storage location: `project_subfolder` (folder, default `""`: the whole project), `include` (globs, default: everything), `exclude` (globs, default: none). `extra="forbid"`, as for all config. An explicit `include: []` stops startup (it would exclude every file). `exclude` overrides `include` |
| P2 | Syntax | hp's own globs, the same matcher as rule `match` globs (`heliopuddle.globs.glob_match_tree`): anchored at the project root, `*` and `?` stay within one folder, `**/` crosses folders, and a glob naming a folder covers everything below it, as in `.gitignore`. Case-sensitive. Invalid or over-long globs stop startup (DEP-07) |
| P3 | Which path | The **project path**, the same path rules, the API and the UI use, including with a `project_subfolder`: write `upload_mirror/**/*.cdf` or `**/*.cdf` |
| P4 | Pruned records | Hard delete. The copy row in that storage location goes. A file left with no copy rows at all goes too (its soft-deleted history rows included), the series' latest version is recomputed, and an empty series loses its `latest_file_id`. Nothing in any store is touched |
| P5 | Last copy | Pruned like any other copy, with a warning that gives the count of files removed from the catalogue entirely. They stay on disk. If the patterns are widened later, the index adopts them again as new files, without their old metadata, `content_date` or `created_by` (documented) |
| P6 | When pruning runs | Patterns are config, so a change takes effect at restart. Config sync compares a hash of the normalised `include` and `exclude` with `storage_location.file_patterns_hash`; on a change it drops index progress, but not copy observations, so the existing adoption run (SVC-18) submits an `index_full`. That run's first phase prunes in bounded, checkpointed keyset pages under the storage-location lock, then lists and adopts anything newly included. One run covers both narrowing and widening, and no new flow is needed. A `project_subfolder` change keeps its STO-23 behaviour (copies reset as for a moved root) |
| P7 | Applied hash | `storage_location.patterns_applied_hash` records the patterns the catalogue has been pruned to. It is set only when a prune phase completes with nothing skipped, so a nightly full index does not rescan every copy row. Index identity (URL + `project_subfolder`) also includes the pattern hash, so an index started under old patterns stops cleanly |
| P8 | Owned copies | A copy with a live token, or in `pending`, `overwriting` or `deleting` state, is not pruned in that pass. It is counted as `skipped`, and the applied hash is not set, so the next full index tries again (after the usual repair of expired operations) |
| P9 | Index listing | A listed file that does not match is dropped before batching and counted as `excluded`. A directory that an exclude glob covers is never descended into (so `**/.git` costs nothing). A directory that no include glob could match below (using `literal_prefix`) is skipped too. `*.hp-tmp` staging files are matched by the path they stand for, so orphan sweeping still works |
| P10 | One predicate | `paths` becomes one pure value object, `PathSettings` in `storage/path_settings.py`. Its `selects(path)` means: inside `project_subfolder`, matching `include`, and not matching `exclude`. Everything that today asks "can this path live here?" for `path_prefix` uses it instead: the API check (`require_covered` → `require_selected`), rule selection (`within` → the destination's `PathSettings`, with SQL narrowing from the prefix and the include literal prefixes), `rule_notify` and the upload object check. Only the mapping from a project path to a store path (`full_path`, `dir_path`, `list_files`) still knows the subfolder. The two keep different meanings: a path outside the subfolder cannot exist there, so it reads as gone (`PathOutsideStorageLocation` stays a `FileNotFoundError`); an excluded path may exist on disk and is just ignored |
| P11 | API | Register, upload reserve and overwrite refuse a path that is not selected with `422`, before anything is written, naming the subfolder or the glob that failed. Reads, deletes and metadata edits of existing records still work until they are pruned. The storage-location record replaces `path_prefix` with `paths: {project_subfolder, include, exclude}`, mirroring the config |
| P12 | Rules | Copy and move rules never select a file that the destination does not select, as the subfolder already works: not counted, retried or moved, and a move leaves the file in its source. A rule's saved continuation hashes the destination's whole `paths` block, and a pattern change drops the watermark of every rule into that storage location, so its next run is full |
| P13 | Clients | The client checks `paths.selects` (pure code in `heliopuddle.storage.path_settings` plus `heliopuddle.globs`, safe for the client and under the DEP-18 floors) before writing, then fails with a clear error. A storage location with a `project_subfolder` still reports `direct_access: false`; one with only patterns keeps direct access |
| P14 | One name | `project_subfolder` everywhere, per the naming convention: YAML `paths.project_subfolder`, API `paths.project_subfolder`, Python (`StorageLocation.project_subfolder`, `strip_path_prefix` → `strip_project_subfolder`, `PathOutsideStorageLocation` kept) and DB: migration `0005` renames `storage_location.path_prefix` to `project_subfolder` (data kept) and adds `file_patterns_hash` and `patterns_applied_hash`. Not `location_subfolder`: it breaks the bare-"location" rule and reads as a folder *inside* the storage location, the opposite of what it does |
| P15 | Version | `0.2.0` → `0.3.0`; `pyproject` milestone `M7A`; M7 marked done in `features.md` |

## Requirements

New:

| ID | Requirement | Verified by |
|---|---|---|
| **STO-26 (M7A)** | **A storage location can be limited by file patterns.** `paths.include` and `paths.exclude` are optional lists of hp globs matched against the project path with folder matching (`glob_match_tree`). A path is selected if it is inside `paths.project_subfolder`, (`include` is omitted or some include glob matches) and no exclude glob matches. Omitted lists mean every path. `include: []`, an invalid glob or one over `MAX_GLOB_LENGTH` stops startup, naming the file and field. `PathSettings.selects(path)` answers this, and `StorageLocation` exposes it for every backend | unit: truth table (file types, hidden files, `.git`, subfolders, exclude beats include, project subfolder + patterns, temp names); config load errors |
| **SVC-31 (M7A)** | **The index considers only selected files.** Full and incremental index runs drop listed files that are not selected (counted as `excluded`) and never descend into a directory that an exclude covers or that no include could reach. Staging files are matched by the path they stand for. A file that is not selected is never added, changed, hashed or marked removed | unit + integration: a tree with excluded types, hidden folders and subfolders adopts only selected files; `.git` is not listed (spy on `list_dir`); an orphan temp file next to an included file is swept |
| **SVC-32 (M7A)** | **Changed patterns prune the catalogue, never the store.** At startup, a changed pattern hash drops the storage location's index progress (not its copy observations) and the watermarks of rules into it, so an adoption `index_full` runs. Its first phase hard-deletes the storage location's copy rows whose paths are no longer selected, in bounded, checkpointed pages under the storage-location lock. A file left with no copy rows is deleted and its series' latest version is recomputed. Copies that are owned or in transition are skipped and retried later. The applied hash is set only when nothing was skipped. A warning counts the copies pruned and the files removed entirely. The store is untouched (every object is still there, same bytes and mtime). Widening the patterns adopts the newly included files in the same run | unit + integration: narrow → rows gone, files on disk identical; a file with a copy elsewhere keeps its file row; latest flips to the previous version; an owned copy survives one run and is pruned by the next; widen → re-adopted; an index started under old patterns does not advance progress; a nightly full index with unchanged patterns does not scan for pruning |
| **API-25 (M7A)** | **The API refuses copies at paths that are not selected.** Register, upload reserve and overwrite refuse such a path with `422` (`loc: body.path`, naming the storage location and the subfolder or glob that failed) before anything is written or reserved. The storage-location record and detail carry `paths: {project_subfolder, include, exclude}` instead of `path_prefix` | API tests for each call: 422 and no row, no object, no reservation; selected paths are unchanged; the record shows the block |
| **SVC-33 (M7A)** | **Rules never copy or move into a storage location that does not select the file.** Rule selection and change notifications use the destination's `PathSettings`: unselected files are not selected, counted, retried or moved. A rule's continuation is invalidated by any change to its destination's `paths` | unit: copy and move rules into an excluding destination select only matching files; a move leaves excluded files in the source; a limit of N counts only selected files; a changed destination pattern makes the next run full |
| **CLI-19 (M7A)** | **The client checks the paths before writing.** `StorageLocationRead.paths` carries the block. `add_file`, `upload` and `sync_file` refuse a path that the target storage location does not select with a clear `ValueError`-derived error before any byte is written, the same in the test fake. This works at the client floors (DEP-18) | `tests/client`: a direct-access write to an excluded path leaves nothing in the store; the fake behaves the same; floor run passes |
| **UI-16 (M7A)** | **The storage page shows the paths.** Each storage location shows its project subfolder, include and exclude globs (or "all files"), and a pruning not yet applied is shown as a note until the applied hash matches | UI test + e2e screenshot |
| **DB-09 (M7A)** | **Pattern hashes are stored.** Migration `0005` renames `storage_location.path_prefix` to `project_subfolder` (values kept) and adds `storage_location.file_patterns_hash` (the configured hash) and `patterns_applied_hash`, both `''` for existing rows, meaning no patterns. Upgrading a database with no patterns configured triggers no pruning or adoption | migration up/down test (the subfolder value survives both ways); upgrade test with no patterns → no adoption run |

Amended:

- **STO-23**: the key moves from `path_prefix` to `paths.project_subfolder`
  (and is renamed in the API, Python and DB). Its
  filtering goes through `PathSettings.selects`, its mapping is unchanged,
  and the index identity includes the pattern hash. Every existing STO-23
  test is moved to the new key and still passes.
- **DEP-07**: config validation covers the `paths` block, and an unknown
  top-level `path_prefix` now fails as an unknown key.
- The index run summary gains `excluded` (SVC-31) and `pruned` (SVC-32);
  SVC-09 (index deployments) is not changed.

Every earlier requirement stays green.

## Docs, examples and tests to update

- `docs/spec/features.md`: add M7A (scope, out of scope, e2e checks, these
  decisions), mark M7 **done**, add M7A to the table.
- `docs/spec/requirements/{storage,services,api,client,ui,db,deploy}.md`: the
  rows above; STO-23 reworded to `paths.project_subfolder`.
- `docs/design/storage.md`: the "Partial storage locations" section becomes
  "Paths: project subfolder and file patterns" (subfolder mapping, patterns,
  `PathSettings`).
- `docs/design/indexing.md`, `rules.md`, `data-model.md`: filtering, the
  prune phase, the new counts, rule selection, columns and the hard-delete
  rule.
- `docs/site/configuration.md` (the storage-location table: drop
  `path_prefix`, add `paths`) and `docs/site/storage.md` (the
  one-folder section, plus examples for file types, hidden files and
  subfolders, and the note that re-adoption loses metadata).
- `examples/config-reference/project.yaml` and any sample configs.
- Every test that sets `path_prefix` in config (5 unit files, 1
  integration) moves to `paths.project_subfolder`, and every
  Python name using `path_prefix` is renamed.
- `pyproject.toml`: `version = "0.3.0"`, `milestone = "M7A"`.

## Build order (test-first, one agent per slice)

1. **Config and predicate** (STO-26, STO-23 amended, DEP-07): the
   `PathSettings` model with `selects`, `may_contain` and a stable
   pattern hash; `StorageLocationConfig.paths`; removal of the top-level
   `path_prefix`; the rename to `project_subfolder` in the API, Python and DB
   (migration 0005); `StorageLocation` built from `PathSettings`; existing
   STO-23 tests moved.
2. **DB** (DB-09): migration 0005, sync of the hashes, reset on change.
3. **Index** (SVC-31, SVC-32): listing filter and directory pruning, the
   prune phase with a checkpoint, the identity change and the summary counts.
4. **API and client** (API-25, CLI-19): `require_selected`, the `paths`
   schema field, the client pre-check and the fake.
5. **Rules** (SVC-33): `within` replaced by the destination's
   `PathSettings`, in selection, notify and the continuation hash.
6. **UI** (UI-16), `docs/site` and examples.
7. **Verify**: unit + integration, coverage ≥ 90%, the REQ matrix, the
   checks below, `uv lock --upgrade` + `check_deps`, then a PR to `main`.

## End-to-end checks

1. `server start` on a folder with `.git/`, hidden files, `*.tmp` and two
   subfolders, with `paths: {include: [science], exclude: ["**/.*",
   "**/*.tmp"]}`: only `science/` files that are not hidden appear in the UI.
2. Narrow the patterns and restart: the adoption run prunes, the UI and API
   no longer show those files, and `find`/`md5sum` of the folder is
   identical before and after.
3. Widen the patterns again: the files come back as new files.
4. `hp add` of an excluded path fails before writing; `curl` register returns
   `422`.
5. A copy rule from primary into a `*.cdf`-only archive copies only `.cdf`
   files; one into a `paths.project_subfolder` mirror still behaves as in M7.
6. Docker image and the Prefect runs show the new summary counts.

## Out of scope

- Patterns changed at runtime without a restart (config stays read-only).
- Project-wide default patterns (YAML anchors cover repetition).
- Case-insensitive matching, negated globs (`!`) and character classes.
- Any change to objects in a store because of patterns.
- A compatibility alias for the old top-level `path_prefix` key.
