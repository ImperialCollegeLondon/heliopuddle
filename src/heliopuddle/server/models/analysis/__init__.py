"""DB access of file analysis: what to analyse, results, progress and figures.

See docs/design/analysis.md.

* ``selection``: which files are new or changed
* ``results``: saving and reading what was found in a file
* ``progress``: the unfinished analysis of a project and its last result
* ``overview``: figures per project and per pattern
"""

from heliopuddle.server.models.analysis.overview import (
    analysis_groups,
    analysis_totals,
    sum_totals,
)
from heliopuddle.server.models.analysis.progress import (
    AnalysisPass,
    analysis_state,
    finish_pass,
    get_progress,
    save_pass,
    unfinished_pass,
)
from heliopuddle.server.models.analysis.results import (
    analysis_condition,
    get_analysis,
    save_result,
    to_summary,
)
from heliopuddle.server.models.analysis.selection import (
    config_hash,
    drop_unselected,
    files_to_analyse,
    forget,
    mark_old_settings,
    unknown_files,
)

__all__ = [
    "AnalysisPass",
    "analysis_condition",
    "analysis_groups",
    "analysis_state",
    "analysis_totals",
    "config_hash",
    "drop_unselected",
    "files_to_analyse",
    "finish_pass",
    "forget",
    "get_analysis",
    "get_progress",
    "mark_old_settings",
    "save_pass",
    "save_result",
    "sum_totals",
    "to_summary",
    "unfinished_pass",
    "unknown_files",
]
