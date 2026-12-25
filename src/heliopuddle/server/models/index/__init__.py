"""DB access for the index flows and accept (SVC-03, SVC-08, SVC-10, API-11).

These functions never touch a store: the services list and hash outside any
transaction, then call these in one write transaction per file. Each write
locks the file's series row first (as every writer does) and recomputes
``is_latest``. See docs/design/indexing.md.

Split by responsibility: :mod:`.targets` (what the DB holds), :mod:`.copies`
(record observations), :mod:`.removal` (gone copies, reset), :mod:`.progress`
(position, counts and last result), :mod:`.prune` (pattern changes)
and :mod:`.accept`.
"""

from heliopuddle.server.models.index.accept import (
    AcceptTarget,
    AmbiguousCopyError,
    NotUnknownError,
    accept_copy_record,
    available_copy_ids,
    get_accept_target,
)
from heliopuddle.server.models.index.copies import (
    count_known_copies,
    index_add_file,
    index_set_copy,
    set_first_hash,
    touch_copies,
)
from heliopuddle.server.models.index.progress import (
    MAX_PROBLEMS,
    IndexPass,
    RunMark,
    finish_index_pass,
    get_index_progress,
    index_problem_count,
    index_state,
    is_carried_on,
    last_finished,
    may_continue,
    save_index_pass,
    unfinished_pass,
)
from heliopuddle.server.models.index.prune import (
    PruneCandidate,
    PruneOutcome,
    patterns_unapplied,
    prune_candidates,
    prune_copy,
    set_patterns_applied,
)
from heliopuddle.server.models.index.removal import (
    RemovalCandidate,
    RemoveOutcome,
    copy_awaits_repair,
    copy_path,
    index_remove_copy,
    removal_candidates,
    reset_observations,
    stale_copies,
)
from heliopuddle.server.models.index.targets import (
    IndexTarget,
    get_index_target,
    get_index_targets,
    lock_index_target,
)
from heliopuddle.server.models.run_state import RETRIES, RETRY_DELAY, STALLED_AFTER, short_error

__all__ = [
    "MAX_PROBLEMS",
    "RETRIES",
    "RETRY_DELAY",
    "STALLED_AFTER",
    "AcceptTarget",
    "AmbiguousCopyError",
    "IndexPass",
    "IndexTarget",
    "NotUnknownError",
    "PruneCandidate",
    "PruneOutcome",
    "RemovalCandidate",
    "RemoveOutcome",
    "RunMark",
    "accept_copy_record",
    "available_copy_ids",
    "copy_awaits_repair",
    "copy_path",
    "count_known_copies",
    "finish_index_pass",
    "get_accept_target",
    "get_index_progress",
    "get_index_target",
    "get_index_targets",
    "index_add_file",
    "index_problem_count",
    "index_remove_copy",
    "index_set_copy",
    "index_state",
    "is_carried_on",
    "last_finished",
    "lock_index_target",
    "may_continue",
    "patterns_unapplied",
    "prune_candidates",
    "prune_copy",
    "removal_candidates",
    "reset_observations",
    "save_index_pass",
    "set_first_hash",
    "set_patterns_applied",
    "short_error",
    "stale_copies",
    "touch_copies",
    "unfinished_pass",
]
