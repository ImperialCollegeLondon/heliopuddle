# File analysis

File analysis opens data files and records what is in them at a high level:
the time range, gaps in time, bad and missing values, and statistics of chosen
columns. It answers "which of my files have a problem, and where?" without
anyone opening them.

## In short

- It is config: `file_analysis:` in the project file says which files, and what
  to expect in them. No code is written for a new kind of file.
- It follows changes. There is no queue: a file is to be analysed as long as
  the `file_analysis` row does not match the file's hash and settings.
- It gives way to everything else.
- One bad file never stops it.

## Configuration

```yaml
file_analysis:
  paths_to_match: ["science/**/*.cdf", "housekeeping/**/*.csv"]
  default_gap_threshold_seconds: 60
  file_patterns:
    - pattern: "science/**/*_1s_*.cdf"
      datetime_column: epoch
      expected_time_between_records: "00:00:01"
      cdf_attributes_to_index: [Data_version]
      columns_to_check:
        - column_name: field_vector
          expected_range: [-100000, 100000]
```

`paths_to_match` selects; the first `file_patterns` entry that matches says how.
Both use the globs of the rest of the config: `*` stays in one folder, `**` spans
folders. A selected file that no pattern matches is still analysed for its
records and gaps, with the default threshold. Every key is described in the
[configuration page](../site/configuration.md#file-analysis).

## What is found in a file

`analysis.readers.analyse_file(local_path, path, config)` is a pure function. It
knows no database and no store.

| Step | What it does |
|---|---|
| Time column | The configured name in any case, else the first column whose name contains `epoch`, `time`, `timestamp` or `date`. A CDF variable of a time type goes before one that only has such a name. ISO text is read with and without fractions in one column; for other dates the order of day and month is found from the values, and noted. Numbers are judged by their size (`times.number_times`): CDF_EPOCH, seconds, milliseconds or microseconds since 1970, each noted; from 1e17 on they are TT2000 if the name has `epoch` or `tt2000`, and otherwise unknown, as nanoseconds since 1970 look the same |
| Gaps | Differences between consecutive times above the threshold: twice the expected interval, else the default. Records are sorted first if they are out of order, with a note, because a step back in time would otherwise hide a gap or invent one |
| Missing values | NaN, null, an empty field |
| Bad values | The variable's `FILLVAL`, the project's `nan_sentinel` (both within 0.1%, since a value stored in single precision loses digits), anything below -1e29, the texts of `match_as_bad_data`, and values outside `expected_range` |
| Runs | Consecutive records with a missing or bad value, with times. `nan_gaps` holds missing and bad ones, `missing_data_gaps` only missing ones. Values outside the range are bad ones. A record with several values counts if any of them does. Each list holds the earliest 1,000 of all columns together |
| Statistics | Per column: values, missing, bad, out of range; least, greatest and mean of the good ones |
| Attributes | The CDF global attributes named in `cdf_attributes_to_index` |
| Notes | Columns that are absent or cannot be read, records without a time, and so on. They never fail the file |

`incomplete` says that something was to be checked and could not be, and the
notes say what: no times, no records, some records without a time, a column that
cannot be read, or none of the listed columns in the file. A pattern may list
the names that a column has in one file or another, so one that is absent is
only noted. The UI shows such a file as "partly checked", never as "no issues".

`null` means "not known", as against `false`, "looked and found none": a file
without a time column has `has_gaps: null`.

Lists stop at 1,000 entries, and `*_count` holds the full number.

## Which files, and when

`models/analysis/selection.py` asks one question: which live files that the
settings select have an `available` copy, and no row with the same `file_hash`
and `config_hash`? The answer is the work. So nothing is lost by a crash, a
missed notification or a restart, and nothing is done twice.

`config_hash` covers all that decides the result: the version of the analyser,
the project-wide values, the globs up to the pattern that applies, and that
pattern. Changing one pattern re-analyses only its files. When the server
starts, analyses made with other settings than now get the `config_hash`
`old settings`, so that they show as out of date without comparing hashes for
every file in a list. `asked for` marks the files that a person wants analysed
again. What was found stays visible in both cases until the new result is there.

The order is: files someone asked for, then the newest, then those that could
not be read before.

| Trigger | How |
|---|---|
| A file is added, overwritten or accepted | `notify_rules` after the commit, as for rules |
| An index ends a run | `services/index.py` |
| The server starts | Only if there is work. Rows of files that are no longer selected are removed first |
| `file_analysis.schedule` | Optional; nothing depends on it |
| A person | "Analyse again" on a file, "Analyse new files now", `analyse_files()` or `POST /projects/{p}/runs` with `kind: analysis` |

Triggers in the same minute share an idempotency key, and none adds a run to a
project that has one waiting. A thousand uploads start one run.

The hash in the row is that of the file record. If the store holds other content
(size or modification time differ), the file is left: the next index sees the
change and starts an analysis. Until then it is left out: `left_out` of the
progress row holds what the index knew of it, so that it neither comes first in
every run nor waits longer than it must. Times are the same if they agree to the
second and one has no fraction: some stores list more digits than they give for
a single file.

## A run

```
choose the files that are left                 once: it takes seconds for 500,000
while there are files:
    stop if 15 minutes are over               -> next run
    every 10 s: files a person asked for come first
    every 30 s: stop if urgent work is late   -> next run in 1 minute
    read the file in a limited child process
    save the result, if the file is still the same
storage did not answer and files were left?   -> next run in 5 minutes, 3 times
```

- **Lowest priority.** The deployment runs one flow at a time for all projects.
  A run holds one of the server's places, so it looks whether an index, rule,
  verify, delete or reconcile run is `Late`, and leaves if so. The child process
  runs at `nice 19`. No storage location is locked: reading does no harm to
  others, and a change while reading is noticed afterwards.
- **Taking turns.** Prefect lets a run that finds no place try again every 30
  seconds. So with several projects the next run of the same project starts a
  minute later, and one that waits comes first. For the same reason a failed run
  ends and submits another: with the retries of a flow it would keep the place
  while it sleeps.
- **Limits.** The child ([`sandbox.py`](../../src/heliopuddle/sandbox.py), shared
  with [previews](preview.md#the-cdf-and-parquet-sandbox)) may use
  `HELIOPUDDLE_ANALYSIS_MEMORY` beyond its libraries and
  `HELIOPUDDLE_ANALYSIS_TIMEOUT`. Starting it costs about 20 ms per file.
- **Progress** is in `file_analysis_progress`, one row per project, saved every
  5 seconds. It describes; it does not steer. An analysis not saved for 5
  minutes is shown as stopped.

| Failure | Result |
|---|---|
| The content cannot be read, or needs more than the limits | Kept as `error` on the file. Tried again when the file or its settings change, or on request |
| The file cannot be read now (permission, I/O) | The same, but every later analysis tries it once |
| The storage location does not answer | Its files are left and the others done. Another run follows 5 minutes later, up to 3 times; the last one fails |
| The database refuses a result | Kept as `error` on the file, and the next file follows |
| The run crashes | The next one starts with what is left |
| The server is killed | Its place becomes free 5 minutes later (the lease is on disk), and the run submitted at the start goes on |

## Tables

`file_analysis` has one row per file and `file_analysis_progress` one per
project; see the [data model](data-model.md#file_analysis-m8). The summary columns
are loaded with every file record; the lists only by `GET /files/{id}/analysis`.

## API, client and UI

- `GET /projects/{p}/analysis?data_from=…&data_to=…`: status, and totals and figures per
  row and day of that period ([below](#the-figures-of-a-period)).
- `GET` and `PUT /projects/{p}/analysis/rows`: the rows that people set.
- `GET /files/{id}/analysis`: everything found in one file.
- `GET /projects/{p}/files?analysis=…`: `issues`, `gaps`, `bad_data`,
  `missing_data`, `failed`, `incomplete`, `clean`, `analysed`, `not_analysed`; repeat it for any of several.
  `data_from`, `data_to`: files with data between these times.
- `analysis` in every file record: the headline.
- Client: `get_file_analysis`, `project_analysis`, `analysis_rows`,
  `set_analysis_rows`, `analyse_files`, and
  `find(analysis=…)`. `FileAnalysis.gap_in_window(start, end)` tells whether a
  file lacks records in a period.
- UI: the Analysis page, a card on the file page, a section in the inspector, a
  view and a filter in Files, and figures on the Overview ([UI](ui.md#file-analysis)).

## The figures of a period

`add_figures` (`models/analysis/overview.py`) reads the analysed files of the period
once and adds up totals, rows and cells in Python, because rows are globs, which SQL
cannot match. The totals of the Overview are of all files and come from SQL alone. With
100,000 analysed files on SQLite, 90 days take about 1 s, and all time 2 s, or 6 s with
ten rows of two globs each; the most globs allowed take 9 s.

`models/analysis/period.py` decides which files have data in a period, once for these
figures and once for the file list, so that a cell and the list behind it agree:

- from `first_timestamp` to `last_timestamp`; `content_date` for a file without them.
- a file counts in every cell it has data in, so the cells of a row can add up to more
  than its files.
- a row, also one of a config pattern, has the files that match its paths, whichever
  pattern they were analysed with: so it equals the list behind it.
- a row with `latest_only` leaves out files without `is_latest`, as `latest_only` of the
  file list does. `is_latest` does not wait for the analysis, so a new version leaves its
  cell empty until it is analysed. Files that match a row but are in none for this reason
  add up in `older`, those that match no row in `other`.
- a gap marks every cell of its file, not only the day of the gap: the file's own page
  shows where it is.
- data later than today (a clock that was wrong) does not move the latest day.

The rows are display only and live in the database (`analysis_rows`), not in the config
file, so that the people who look at the data can change them without a deployment. The
patterns in the config stay what decides how a file is analysed. Saving locks the
project's row, since the first rows have none of their own. At most 100 globs in all rows
keep the page quick, and at most 200 characters in each keep its links short.

## Code layout

```
heliopuddle/analysis/              one file: readers, timing, columns, result
heliopuddle/sandbox.py             run a function in a limited child process
heliopuddle/config/models/analysis.py
server/models/analysis/            selection, results, progress, overview, period, rows
server/services/analysis.py        the flow
server/services/analysis_run.py    one run: files, limits, failures
server/services/analysis_submit.py starting runs
server/services/analysis_status.py, analysis_names.py, deploy_analysis.py
server/ui/pages/analysis/          the page, its period and rows, the card of the file page
```

pandas is imported only by `heliopuddle.analysis`, that is, only in the child
processes, so the server stays small.

## Not included

Analysis across files (is a whole day missing?), plug-in analysers, plots, and
a history of analyses of earlier content.
