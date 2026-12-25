# File analysis: plan

M8 as built. It replaces the earlier idea of a pipeline framework with plug-in analysers. Design:
[file analysis](../../design/analysis.md).

## Goal

Move the file analysis of an existing mission pipeline into heliopuddle as a general tool, with the
same logic, the same configuration and as nearly as possible the same table, so that anyone sees which
data files have gaps or bad data and what is in each file.

## Kept from the origin

- The `file_analysis:` keys: `paths_to_match`, `file_patterns`, `datetime_column`,
  `expected_time_between_records`, `cdf_attributes_to_index`, `columns_to_check` with their
  defaults, `default_gap_threshold_seconds` and `nan_sentinel`. A block can be copied over.
- The columns of `file_analysis`, by name and meaning, and the shape of their JSON.
- What counts as a gap, a missing value and a bad value.

## Changed, and why

| # | Was | Now | Why |
|---|---|---|---|
| 1 | `max_files_per_run` | Runs of at most 15 minutes that follow each other | Same strategy as indexing; nothing to tune. The key is refused |
| 2 | Records out of time order: a negative step, and gaps between unsorted records | Sorted first, with a note | A step back hid gaps and gave a negative interval |
| 3 | Percentages of values used the number of records | The number of values | A variable with 3 values per record could be 300% bad |
| 4 | Globs from `fnmatch`: `*` spans folders | heliopuddle globs: `*` stays in a folder, `**` spans | One meaning in one config file. For the settings it was moved with, the same sample files are selected; `**/` also matches no folder, and `[...]` is refused |
| 5 | A text that stands for bad data counted as bad and as missing | Only as bad | It is one value |
| 6 | Lists of any length | At most 1,000 entries and the full count | A file with a gap at every record made rows of many megabytes |
| 7 | Read in the worker process | Read in a child process with limits | One broken file could take the worker down |
| 8 | Failed files were tried again by every run | Again when the file or the settings change, or on request | The same failure would be repeated for ever |
| 9 | A re-analysis only when the file changed | Also when its settings changed | Otherwise a new range or column applies only to new files |
| 10 | Numbers as times: CDF times only in a column called `epoch`, otherwise nanoseconds since 1970 | Judged by their size, and unknown if they could be two kinds | CDF times under another name were dated 30 years early, without a word |
| 11 | ISO times read in the form of the first row | Every ISO form in one column | Rows with whole seconds among fractions had no time, which hid gaps |
| 12 | One time outside 1678 to 2261 failed a CSV or Parquet file | That record has no time, with a note | As in a CDF |
| 13 | A value within 0.1 % of the fill value was bad | Equal to it, in single precision for floats | Good whole numbers near the fill value were bad |
| 14 | `NA` and `N/A` in a CSV were missing values | Bad data, as `match_as_bad_data` says | The setting had no effect there |
| 15 | Values out of range were counted, but not where they are | Among the runs of `nan_gaps` | The place is what one looks for |
| 16 | A column of texts: all missing | Only empty ones, with a note | A status column is not missing |
| 17 | A row with an extra separator shifted all columns | What is too much is cut off | The wrong column was read as times |
| 18 | `has_bad_data`, `has_missing_data` null if none was found | `false`; null: not checked | "Not looked for" and "none" differ |

New columns: `file_hash`, `config_hash`, `pattern`, `error`, `notes`, `incomplete` and the counts of the
three lists.

## Checks

The origin's analyser and this one ran on the same 54 sample files: the same files were selected with
the same patterns, and all values agree, except the least and median interval of 3 files whose records are
out of order (change 2), the years of 3 CSV files with CDF times under another name (change 10) and
`false` for null (change 18). Unit tests per rule; flow tests of every failure; an integration test with real
Prefect and one with Postgres; a browser test of the pages; then the pull request image on a test
environment.

## Adversarial review

Three reviews tried to break it: the analyser, the pages with API and client, and the runs with the
database. What they found is fixed and has tests. The worst:

| Found | Now |
|---|---|
| A server killed during an analysis held the only place for ever: no analysis ever again | The embedded Prefect keeps its leases on disk; they expire in 5 minutes. This was so for the locks of indexing, too |
| 0.8 s per file in a real run, 24 ms in tests | 24 ms: what a child process needs is loaded once |
| A storage location that did not answer stopped the analysis of every project for 15 minutes | The run ends, and another tries later |
| A project with many files overtook all others at the end of every run | They take turns |
| Files that changed before they were indexed kept runs going without an end | Left out until they are indexed |
| Choosing the next 50 of 500,000 files took 2.5 s each time | Chosen once per run |
| Times under another name than `epoch` were off by 30 years or missing | Change 10 to 12 above |

Left as it is: a file that matches no pattern is only checked for gaps; one with a single record counts as
having none; a damaged file that never ends to be read is given up after `HELIOPUDDLE_ANALYSIS_TIMEOUT`.

## Period and rows of the Analysis page

Added after the first use on a test environment: any period, and rows with their own paths (ANA-10,
API-27, UI-19, UI-20). Another review tried to break it. Fixed, with tests:

| Found | Now |
|---|---|
| The latest day was that of the latest start: files of many days hid recent data | The latest end, up to today |
| A cell could lead to more files than it counted | Rows count by path, as the file list does, and links list analysed files only |
| Dates such as year 1 or 9999 broke the page or gave thousands of cells | Refused or left out |
| The most rows allowed took 81 s for 100,000 files | At most 100 paths, 9 s |
| Two people who saved the first rows at once: an error. Later: the first one's work was lost | One waits; the second is told, and can save again |
| Saving an empty form removed the rows of everyone | Refused |

Then rows of the latest versions only. Found while trying to break it: older versions that such a row
leaves out looked like files that nobody has a row for, so the page counts them separately.
