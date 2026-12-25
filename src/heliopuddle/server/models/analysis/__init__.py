"""DB access of file analysis: what to analyse, results, progress and figures.

See docs/design/analysis.md.

* ``selection``: which files are new or changed
* ``results``: saving and reading what was found in a file
* ``progress``: the unfinished analysis of a project and its last result
* ``overview``: figures per project, per row and per day
* ``period``: the period they cover
* ``rows``: the rows that people set for the page
"""

from heliopuddle.server.models.analysis.overview import (
    Wanted,
    add_figures,
    analysis_totals,
)
from heliopuddle.server.models.analysis.period import data_between
from heliopuddle.server.models.analysis.progress import (
    AnalysisPass,
    analysis_state,
    finish_pass,
    forget_progress,
    get_progress,
    mark_interrupted,
    save_pass,
    unfinished_pass,
)
from heliopuddle.server.models.analysis.results import (
    analysis_condition,
    get_analysis,
    save_result,
    to_summary,
)
from heliopuddle.server.models.analysis.rows import get_display_rows, set_display_rows
from heliopuddle.server.models.analysis.selection import (
    ASKED_FOR,
    OLD_SETTINGS,
    as_indexed,
    config_hash,
    drop,
    files_to_analyse,
    mark,
    rows_not_selected,
    rows_to_ask_for,
    rows_with_old_settings,
    still_as_indexed,
    unknown_files,
)

__all__ = [
    "ASKED_FOR",
    "OLD_SETTINGS",
    "AnalysisPass",
    "Wanted",
    "add_figures",
    "analysis_condition",
    "analysis_state",
    "analysis_totals",
    "as_indexed",
    "config_hash",
    "data_between",
    "drop",
    "files_to_analyse",
    "finish_pass",
    "forget_progress",
    "get_analysis",
    "get_display_rows",
    "get_progress",
    "mark",
    "mark_interrupted",
    "rows_not_selected",
    "rows_to_ask_for",
    "rows_with_old_settings",
    "save_pass",
    "save_result",
    "set_display_rows",
    "still_as_indexed",
    "to_summary",
    "unfinished_pass",
    "unknown_files",
]
