# File analysis requirements

Component: `heliopuddle.analysis` (reading one file) and the analysis modules of
`heliopuddle.server.services` and `models`. Design:
[file analysis](../../design/analysis.md).

**ANA-01 (M8)** **Which files are analysed is config.** A project's
`file_analysis:` block sets `paths_to_match` (globs), `file_patterns`,
`default_gap_threshold_seconds`, `nan_sentinel` and an optional `schedule`. A
live CDF, CSV or Parquet file that a path glob matches is analysed with the
first file pattern that matches it, or with the defaults if none does. A
project without the block has no analysis. Wrong globs, intervals, ranges and
unknown keys stop the start with a message (DEP-07).
*Verify:* config tests; flow tests with and without the block.

**ANA-02 (M8)** **One analysis per file is stored**, in `file_analysis`
(DB-11): record count, first and last time, gaps, time between records, gaps
of bad and missing data, statistics per checked column, chosen CDF global
attributes, the pattern used, and notes on what could not be checked. A file of
which something could not be checked is `incomplete`, and is not called free of
issues. Only the latest analysis is kept.
*Verify:* flow tests that read a file through to the row.

**ANA-03 (M8)** **Gaps in time.** A gap is a time between two records of more
than twice the pattern's `expected_time_between_records`, or more than the
default threshold where a pattern sets none. Each gap has a start, end and
length; the analysis also has the total length of the gaps, the time without
gaps, and the least, greatest, mean and median time between records. The time
column is the configured one, else the first whose name looks like a time.
Records out of order are sorted first, and that is noted. A file without times
says so (`has_gaps` null) and is not called free of gaps. A time that is not
known or lies outside the years 1678 to 2261 is left out and noted. At most 1,000
gaps are listed, the earliest, and all are counted.
*Verify:* unit tests per rule.

**ANA-04 (M8)** **Bad and missing data.** For each column in
`columns_to_check`: missing values (empty, null, not a number), bad values
(fill values, the sentinel, the texts of `match_as_bad_data`, values outside
`expected_range`), and least, greatest and mean good value. Runs of records
with missing or bad values are listed with their times, in time order, at most
1,000. Each check can be switched off; then its count is null, not 0. A column
that is not in the file is noted and does not fail the analysis; if none of them
is there, the file is `incomplete`.
*Verify:* unit tests per kind of value.

**ANA-05 (M8)** **CDF, CSV and Parquet** files with the same content give the
same analysis. CDF variables with several values per record, `FILLVAL`,
all CDF time types and columns of lists of equal length are supported. Times may
be ISO 8601 text, with or without a fraction in the same column, or numbers: CDF
times, or seconds, milliseconds or microseconds since 1970, told apart by their
size. A number that could be two of them is not guessed at but noted.
*Verify:* unit tests with files of each format.

**ANA-06 (M8)** **A bad file harms nothing.** A file is read in a child process
limited in memory (`HELIOPUDDLE_ANALYSIS_MEMORY`) and time
(`HELIOPUDDLE_ANALYSIS_TIMEOUT`). Content that cannot be read, or needs more,
is reported on the file and tried again only when the file or its settings
change, or on request. A file that cannot be read for a reason of the storage
location is tried again by the next analysis. A storage location that does not
answer ends the run once the other files are done, and another run is scheduled
5 minutes later, up to 3 times; the analyses of other projects go on meanwhile.
A result that the database refuses is reported on its file. Storage without local file paths is read through a
temporary copy of at most `HELIOPUDDLE_ANALYSIS_MAX_BYTES`, made within
`HELIOPUDDLE_ANALYSIS_TIMEOUT`.
*Verify:* flow tests of each case.

**ANA-07 (M8)** **Every change is analysed, without anyone asking.** A file is
analysed when it has no analysis, or when its content or the settings that
apply to it are others than those its analysis was made from. Adding,
overwriting, accepting, indexing or restoring a file starts an analysis within
a minute; so do every index, the start of the server and the optional
schedule. Files asked for by a person come first, then the newest. A result for
content that was replaced meanwhile is not stored; the file is left out until it
is indexed again. A file that the settings no
longer select loses its analysis.
*Verify:* flow and submission tests.

**ANA-08 (M8)** **Least urgent work.** One deployment, `analyse_files`, runs one
analysis at a time for all projects, one file at a time, at the lowest CPU
priority, without locking a storage location. A run ends after
`HELIOPUDDLE_ANALYSIS_MAX_RUN_TIME` (default `15m`) and the next continues. It
also ends as soon as an index, rule, verify, delete or reconcile run is late,
and continues a minute later. If several projects are analysed, each run is
followed by one of another project that waits. At most one run waits per project.
A server that was killed goes on within minutes after its next start.
*Verify:* flow tests of both ends; submission tests; an integration test with
real Prefect.

**ANA-09 (M8)** **How it stands is visible**: per project the state, progress,
last result and failures of the analysis (`file_analysis_progress`), how many
files have which kind of issue, and the same per row (ANA-10) and per day of data.
The figures are of a period, any first and last day or all time: the files with data
in it, by the times that the analysis found, or by the content date of a file without
known times. Unless asked otherwise it is the last 90 days, or, if they have no data,
the 90 days up to the latest that has. Files that have neither times nor a content date
only count in all time; how many they are, and how many of them have issues, is given. Over more than 92 days the figures
are per week, over more than 92 weeks per month, over more than 92 months per year.
Days before 1900 or after 2200 are refused, and such times in a file, or times in the
future, do not move the period.
*Verify:* API tests (API-26) that compare the figures with the file list; UI tests
(UI-18, UI-19).

**ANA-10 (M8)** **People choose the rows.** The figures are shown in one row per
pattern of the config (without patterns, per glob of `paths_to_match`), or in the rows that an operator set for the project: each with a
name and one or more path globs, so that a row can pick out one set of files where a
pattern covers many. A row can be limited to the latest version of each file
(`is_latest`), so that problems which a newer version solved do not show; until that
version is analysed, the row has neither. A file counts in every row it matches; how many
match none is given, and apart from them how many are in no row only because they are
older versions. The rows are kept in the database (DB-11), are the same for everyone, and change
nothing about which files are analysed or how.
*Verify:* API tests (API-27) and UI tests (UI-20).
