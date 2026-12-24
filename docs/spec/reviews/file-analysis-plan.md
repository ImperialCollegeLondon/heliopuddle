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
| 4 | Globs from `fnmatch`: `*` spans folders | heliopuddle globs: `*` stays in a folder, `**` spans | One meaning in one config file. Patterns with `**` select the same files |
| 5 | A text that stands for bad data counted as bad and as missing | Only as bad | It is one value |
| 6 | Lists of any length | At most 1,000 entries and the full count | A file with a gap at every record made rows of many megabytes |
| 7 | Read in the worker process | Read in a child process with limits | One broken file could take the worker down |
| 8 | Failed files were tried again by every run | Again when the file or the settings change, or on request | The same failure would be repeated for ever |
| 9 | A re-analysis only when the file changed | Also when its settings changed | Otherwise a new range or column applies only to new files |

New columns: `file_hash`, `config_hash`, `pattern`, `error`, `notes` and the counts of the three lists.

## Checks

The origin's analyser and this one ran on the same 54 sample files: the same files were selected with
the same patterns, and all values agree except the least and median interval of 3 files whose records are
out of order (change 2). Unit tests per rule; flow tests of every failure; an integration test with real
Prefect and one with Postgres; a browser test of the pages; then the pull request image on a test
environment.
