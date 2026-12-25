# Configuration

Each project is one YAML file. The server reads every `*.yaml` and `*.yml` file
in the directory named by `HELIOPUDDLE_CONFIG_DIR` (default `config`, `/config`
in the Docker image), in file name order. Project names must be unique. With no
project files it writes and loads a `default` project instead (see the
[quick start](quick-start.md)).

- Configuration is validated at startup. A mistake stops the server with the
  file, the field (and the rule name for a rule) and the problem.
- Configuration is read-only through the API: edit the file and restart.
- `${VAR}` and `${VAR:-default}` are expanded from the environment in each
  storage location's `url` and in every string of its `storage_options`. Use it
  for secrets and machine-specific paths. An unset variable with no default is
  an error.
- Secrets can also come from Prefect: see
  [credentials from Prefect blocks](#credentials-from-prefect-blocks).
- **Durations** are `<number><unit>` parts: `s`, `m` (minutes), `h`, `d`, `w`,
  `mo` (30 days) and `y` (365 days), such as `30d`, `1h30m` or `1y6mo`.
- **Sizes** are bytes or a string with decimal (`500MB`, `2GB`) or binary
  (`1GiB`, `2TiB`) units.
- **Schedules** are five-field cron expressions, such as `"17 2 * * *"`
  (UTC). Quote them.
- **Globs** are relative paths using `*`, `**` and `?`, matched against the
  whole path inside the storage location, such as `science/**/*.csv`.

A complete file that sets every option is in
[`examples/config-reference/project.yaml`](https://github.com/alastairtree/heliopuddle/blob/main/examples/config-reference/project.yaml),
and is shown in full [at the end](#full-example). A test loads it, so it stays
valid.

## Project

| Option | Type | Default | Meaning |
|---|---|---|---|
| `project` | name | required | Project name: letters, digits, `_`, `.`, `-`. |
| `storage_locations` | list | required | One or more [storage locations](#storage-locations). |
| `index` | mapping | all defaults | [Indexing](#index) settings. |
| `versioning` | list | one default number rule | [Version rules](#versions-versioning). `[]` turns versioning off. |
| `rules` | list | none | [Archiving rules](#rules). |
| `reconcile` | mapping | all defaults | [Reconcile](#reconcile) settings. |

## Storage locations

Each entry of `storage_locations`. Any
[fsspec](https://filesystem-spec.readthedocs.io/) backend works: local, SMB,
SFTP, S3, Azure Blob and GCS (install the matching extra).

| Option | Type | Default | Meaning |
|---|---|---|---|
| `name` | name | required | Used by rules, the API and the UI. Unique in the project. |
| `url` | string | required (or `block`) | fsspec URL of the root, such as `file:///data` or `s3://bucket/prefix`. May hold `{{ prefect.blocks.secret.<name> }}`. A local root must be in a directory listed in `HELIOPUDDLE_ALLOWED_LOCAL_ROOTS` (see [Storage locations](storage.md#local-directories)), and may not be, or contain, hp's data directory or config directory. |
| `block` | Prefect block name | none | A Prefect `RemoteFileSystem` block to use instead of `url`: its `basepath` is the URL and its `settings` the storage options. Set `url` or `block`, not both. |
| `storage_options` | mapping, or one placeholder | `{}` | Passed to fsspec (credentials and so on), merged over the block's settings. Any string may hold `{{ prefect.blocks.secret.<name> }}`; a single placeholder instead of the mapping supplies the whole mapping from a Secret block holding JSON. |
| `accept_external_changes` | bool | `true` | Tolerate files changed in the store by something other than hp. |
| `create_root` | `true`, `false` or `auto` | `auto` | Create a missing root. `auto` creates it except on object stores, whose bucket or container must already exist. |
| `quota` | size | none | Cap on the indexed size of the location. Rules check it before copying or moving in. |
| `paths` | mapping | all files | Which project paths this storage location holds. `project_subfolder` is the project folder its root holds, e.g. `upload_mirror`: the file `upload_mirror/x.csv` is stored at `x.csv` in it, and files outside the folder cannot have a copy there (default `""`, the whole project). `include` and `exclude` are lists of globs matched against the project path (default: every path); `exclude` overrides `include`, and `include: []` is refused. See [one folder](storage.md#a-storage-location-that-holds-one-folder) and [choosing which files](storage.md#choosing-which-files-a-storage-location-holds). |

### Credentials from Prefect blocks

Secrets can be kept in Prefect instead of the YAML or the environment. Create
the blocks in the Prefect UI (Blocks page) or in Python:

```yaml
storage_locations:
  - name: archive
    url: az://archive/data
    storage_options:
      account_name: myaccount
      account_key: "{{ prefect.blocks.secret.archive-key }}"   # a Secret block
  - name: offsite
    url: s3://offsite/data
    storage_options: "{{ prefect.blocks.secret.offsite-options }}"  # Secret holding a JSON mapping
  - name: partner
    block: partner-fs              # a RemoteFileSystem block: basepath and settings
    storage_options:
      anon: false                  # merged over the block's settings
```

- `{{ prefect.blocks.secret.<name> }}` is Prefect's own placeholder syntax.
  Block names use lowercase letters, digits and dashes. The syntax is checked
  at startup; the values are read when the storage location is used.
- A value that is only the placeholder takes the secret's JSON object or array
  when it holds one; otherwise its text. Placeholders inside a longer string
  are replaced by the secret's text.
- Prefect stores a `RemoteFileSystem` block's settings as plain text: keep
  secrets in Secret blocks and reference them from the settings with
  placeholders.
- A missing block never stops the server. The storage location is
  **incomplete**: startup skips its root check with a warning, runs and API
  calls that need it fail with a message naming the file, field and block,
  and the storage pages show a warning with a link to Prefect's blocks page.
  Blocks are cached for 60 seconds, so a block you create starts working
  within a minute, without a restart.
- Resolved secrets are hidden in logs and error messages.

## Index

Indexing keeps the catalogue in step with the store: it finds files that were
added, changed or removed there directly. The `index` block says when. Every
key is optional.

| Option | Type | Default | Meaning |
|---|---|---|---|
| `schedule` | cron | none | When to index every storage location of the project, in UTC. Without it, only on demand. |
| `recent` | [recent folders](#recent-folders) | none | Also index only the recent folders, more often. |
| `settle_time` | duration | `60s` | Leave files modified more recently than this (they may still be written) to the next index. |
| `reverify_after` | duration | `1h` | Repair copies stuck in `pending` or `deleting` for longer than this. |

An index lists the whole storage location and reads only files that are new or
changed. It works in runs of at most 15 minutes. If there is more to do, the
next run starts at once and carries on from there; otherwise the next one is the
next scheduled one. The time limit is the environment variable
[`HELIOPUDDLE_INDEX_MAX_RUN_TIME`](environment.md) and holds for every project.
A new storage location is indexed when the server starts, whatever the schedule.

The page of a storage location shows what its index is doing and how far it is.
**Index now** starts one.

What an index does when something is wrong:

| Problem | What happens |
|---|---|
| A file cannot be read | It is listed under **Needs attention** as `unknown`, with the reason. The index goes on, and every later index tries the file again. |
| A folder cannot be listed | It is a problem on the storage location's page, also under **Needs attention**. The files already known in it are kept. |
| The storage location does not answer | The run is tried again 3 times, 5 minutes apart, from where it stopped, and then by the next scheduled index. |
| The storage location is empty, but heliopuddle knows files there | The index fails, because most likely nothing is mounted. No file is marked as removed. If you did empty it, put any file in it and index it again. |

### Recent folders

You need this only if listing the whole store takes long **and** its folders
are named by date. Then list the recent folders every few minutes, and
everything once a day:

```yaml
index:
  schedule: "0 3 * * *"
  recent:
    folders: ["science/{date:%Y/%m/%d}"]
    schedule: "*/10 * * * *"
```

| Option | Type | Default | Meaning |
|---|---|---|---|
| `folders` | list of templates | required | The folders to index, with `{date:<strftime>}` for the day. |
| `lookback` | duration | `2d` | How many days back to go. At most 500 folders in all. |
| `schedule` | cron | none | When to index them, in UTC. Without it, only on demand. |

### Upgrading from version 0.3 and earlier

Back up the database before you upgrade: version 0.3 cannot use it afterwards.
To go back, restore the backup and delete the deployment
`index_storage_location/index-storage-location` in Prefect. Schedules of the
indexes that you had paused in Prefect start again, because the deployments are
new.

The full and incremental indexes are now one, and there are no batches to
tune. A project file with an old key stops the server with a message that names
it:

| Old | Now |
|---|---|
| `full_schedule` | `schedule` |
| `incremental_schedule` | `schedule`, or `recent.schedule` with `recent.folders` |
| `incremental_prefixes`, `incremental_lookback` | `recent.folders`, `recent.lookback` |
| `batch_size`, `batch`, `retrigger`, `pause_between_runs`, `lock_timeout`, `incremental_overlap` | remove them |

### Batch limits

Used by `options.batch` of a rule. A run stops after the file
that reaches the first limit and continues in a follow-up run. Each limit is
optional and must be positive, but at least one must stay set.

| Option | Type | Default | Meaning |
|---|---|---|---|
| `max_files` | int | `100` | Files per run. |
| `max_bytes` | size | `1GB` | Bytes per run. |
| `max_duration` | duration | `30m` | Time per run. |

## File analysis

File analysis opens data files (`.cdf`, `.csv`, `.parquet`) and records their time
range, gaps in time, and bad and missing values. The **Analysis** page shows which files
have issues, and the page of a file shows where they are. Leave the `file_analysis`
block out to switch it off.

A file is analysed within a few minutes after it is added or changed, and again when
the settings that apply to it change. Analysis is the least urgent work: it reads one
file at a time, in runs of at most 15 minutes, and waits when indexes or rules need the
server.

The Analysis page shows the last 90 days, or any other period you choose at the top of it,
with a row of coloured cells per pattern. Patterns are often wide. To follow one set of
files, select **Edit rows** on the page and give each row a name and its own paths, for
example `science/**/*_norm_*.cdf`. Tick **Latest versions only** to leave out files that
have a newer version, so that a row shows how the data stands now. The rows are the same for everyone, need the role
`hp-operator` to change, and do not affect which files are analysed.

```yaml
--8<-- "examples/config-reference/project.yaml:file_analysis"
```

| Option | Type | Default | Meaning |
|---|---|---|---|
| `paths_to_match` | list of globs | required | Which files to analyse. `*` matches within one folder, `**` across folders. `[...]` is refused. |
| `file_patterns` | list | none | What to expect in them; the first entry whose `pattern` matches a file applies. Other files are checked for gaps only. |
| `default_gap_threshold_seconds` | number | `60` | A longer time between two records is a gap, where a pattern sets no `expected_time_between_records`. |
| `nan_sentinel` | number | `-9.999999848243207e+30` | A number that means "not measured". It counts as bad data. |
| `schedule` | cron | none | Also look for files to analyse at these times, in UTC. Not needed: file changes and indexes start it. |

Each entry of `file_patterns`:

| Option | Type | Default | Meaning |
|---|---|---|---|
| `pattern` | glob | required | The files it applies to. |
| `datetime_column` | text | found by name | The column or CDF variable with the time of each record. By default the first whose name contains `epoch`, `time`, `timestamp` or `date`. |
| `expected_time_between_records` | `"HH:MM:SS"` | none | How far apart records are, in quotes; fractions are allowed (`"00:00:00.200"`). More than twice this is a gap. At most 10 years. |
| `cdf_attributes_to_index` | list | none | CDF global attributes to show on the file's page. |
| `columns_to_check` | list | none | Columns or CDF variables to check for bad and missing values. |

Each entry of `columns_to_check`:

| Option | Type | Default | Meaning |
|---|---|---|---|
| `column_name` | text | required | The name, exactly as in the file. |
| `check_for_empty` | bool | `true` | Look for missing values: empty, null or not a number. In a CSV file the texts `NULL`, `None`, `NaN` and `#N/A` are empty too. |
| `check_for_bad_data` | bool | `true` | Look for fill values, the texts below and values out of range. |
| `match_as_bad_data` | list of texts | `NA`, `N/A`, `-` and the sentinel | Texts in CSV and Parquet files that stand for bad data. One that is a number, such as `"-999"`, also matches `-999.0`. |
| `expected_range` | `[min, max]` | none | Values outside are bad data. |

What happens when something is wrong:

| Problem | What happens |
|---|---|
| A file cannot be read, or needs too much time or memory | It is listed under **Data issues** with the reason, and tried again when it or its settings change, or with **Analyse again** on its page. The limits are [environment variables](environment.md). |
| A column is not in the file | The rest is analysed; a note on the file's page says so. You can list the names that a column has in one file or another. |
| Something could not be checked: the file has no times, no records or none of the listed columns | It is marked **partly checked**, and its page says why. |
| The storage location does not answer | The run is tried again 3 times, 5 minutes apart, and then with the next change or index. |

## Versions (`versioning`)

The file name decides a file's series and version. The `versioning` list holds
rules tried in order: the first rule whose `paths` match **and** whose
`extraction_pattern` is found in the file name decides. A file matched by no
rule is unversioned. If you set nothing, a project gets one rule that reads
`file_v12.csv` as version 12; set `versioning: []` to switch versioning off.

| Option | Type | Default | Meaning |
|---|---|---|---|
| `paths` | list of globs | required | Which files the rule applies to. |
| `version_type` | `number` or `text` | `number` | `number` is an integer; `text` compares as a string. |
| `extraction_pattern` | regex | required | Searched in the **file name**. A named group `version` is the version, else the whole match. A named group `date` (`YYYYMMDD` or `YYYY-MM-DD`) also sets the content date. |
| `version_text` | format string | none | `text` rules only: builds the version from the named groups, such as `{major:0>3}.{minor:0>4}`. Pad numbers so string order is version order. |
| `ignore_in_series` | list of group names | `[]` | Named groups that do not split a series, such as `ext` to treat `.csv` and `.json` as one series. |

```yaml
--8<-- "examples/config-reference/project.yaml:versioning"
```

## Rules

Rules copy, move or delete files on a schedule or on demand. Each rule selects
files in a `source` storage location and acts on them in batches. Only `name`,
`action`, `source`, `match.paths` and (for copy and move) `destination` are
required.

| Option | Type | Default | Meaning |
|---|---|---|---|
| `name` | name | required | Unique in the project. |
| `action` | `copy`, `move` or `delete` | required | `move` deletes the source only after the destination hash is verified. |
| `source` | storage location | required | Where files are read from. |
| `destination` | storage location | required for copy and move | Where files go. Not allowed for `delete`; must differ from `source`. |
| `match` | mapping | required | Which files to select, below. |
| `options` | mapping | all defaults | How to transfer, below. |
| `enabled` | bool | `true` | `false` stops the rule running. It can also be toggled at runtime, and both must allow it. |
| `schedule` | cron | none | Without it the rule runs on demand and when matching files change. |

### `match`

| Option | Type | Default | Meaning |
|---|---|---|---|
| `paths` | list of globs | required | Include globs. |
| `exclude` | list of globs | `[]` | Exclude globs. |

In `paths` and `exclude`, a glob that names a folder also covers every file
below it: `exclude: [science/2026/03]` (or `science/2026/03/`) leaves out the
whole folder, the same as `science/2026/03/**`.
| `is_latest` | bool or `null` | `null` | `null`: every version. `true`: only the latest. `false`: all but the latest. |
| `age` | mapping | no age filter | Age criteria. Every criterion given must hold. |

`age` takes up to four dates; each takes `older_than`, `younger_than` or both (a
range):

| Date | Meaning |
|---|---|
| `modified` | Modified time of the source copy. |
| `created` | When hp first recorded the file. |
| `content_date` | The file's content date. A file without one never matches. |
| `arrived` | When the file arrived in the source location (including by a rule). Use it as a cooling-off period. |

A bound is a duration counted back from the start of the run (`30d`) or an
absolute ISO date or time (`2026-01-01`, UTC when no zone is given).
`older_than` selects dates before the cutoff and `younger_than` dates at or
after it. A range that can never match is rejected.

### `options`

| Option | Type | Default | Meaning |
|---|---|---|---|
| `overwrite` | bool | `false` | Replace a different file already at the destination. |
| `check_for_space` | bool | `true` | Check the destination has room before transferring. |
| `check_for_space_overhead` | size | `2GB` | Free space to keep beyond the file being transferred. |
| `update_only_if_newer` | bool | `false` | When the destination has different content, skip it if the destination copy is newer than the source (instead of overwriting or reporting a conflict). |
| `dry_run` | bool | `false` | Log what would happen and change nothing. |
| `retrigger` | bool | `true` | Start a follow-up run while work remains. |
| `pause_between_runs` | duration | `30s` | Wait before a follow-up run. |
| `batch` | [batch limits](#batch-limits) | see above | When a run stops and continues. |

```yaml
--8<-- "examples/config-reference/project.yaml:rules"
```

## Reconcile

Settings for reconcile runs, which bring files in line with the rules.

| Option | Type | Default | Meaning |
|---|---|---|---|
| `schedule` | cron | none | When to reconcile. Without it, run on demand. |
| `verify` | bool | `false` | Re-hash available copies on scheduled runs. |
| `rules` | list of rule names | `null` (all rules) | Rules to reconcile on scheduled runs. |
| `max_rule_passes` | int | `3` | Rule passes to reach a stable state. |
| `max_failures` | int | `5` | File failures before a pass stops. |

## Full example

```yaml
--8<-- "examples/config-reference/project.yaml"
```
