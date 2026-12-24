"""File analysis: what is in the files, and where it has gaps or bad data (CLI-20)."""

from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import quote

from heliopuddle.client._files import FilesMixin
from heliopuddle.server.schemas import (
    AnalysisRunRequest,
    FileAnalysisRead,
    ProjectAnalysis,
    RunInfo,
)


class AnalysisMixin(FilesMixin):
    """File analysis calls of :class:`HelioPuddleClient`."""

    def get_file_analysis(self, path_or_id: str | int) -> FileAnalysisRead | None:
        """Return what file analysis found in a file (``GET /files/{id}/analysis``).

        Args:
            path_or_id: the path of a live file, or a file id.

        Returns:
            Its times, gaps, column statistics and attributes, or None if the
            file was not analysed (yet).

        Raises:
            NotFoundError: no such file.
        """
        file_id = (
            path_or_id if isinstance(path_or_id, int) else self.get_file_by_path(path_or_id).id
        )
        found = self._request("GET", f"/files/{file_id}/analysis").json()
        return None if found is None else FileAnalysisRead.model_validate(found)

    def project_analysis(
        self, project: str | None = None, *, status_only: bool = False
    ) -> ProjectAnalysis:
        """Return how file analysis stands in a project (``GET /projects/{p}/analysis``).

        Args:
            project: the project; defaults to the client's project.
            status_only: only what it is doing, which is quicker: the totals and
                groups are left empty.

        Raises:
            NotFoundError: if the project is unknown or not readable.
        """
        name = self._project() if project is None else quote(project, safe="")
        params = {"status_only": "true"} if status_only else None
        response = self._request("GET", f"/projects/{name}/analysis", params=params)
        return ProjectAnalysis.model_validate(response.json())

    def analyse_files(
        self, file_ids: Sequence[int] | None = None, path: str | None = None
    ) -> RunInfo:
        """Analyse the new and changed files now (``POST /projects/{p}/runs``).

        Files are analysed by themselves after they change. Use this to have
        some analysed again that did not. It returns at once; follow the run
        with :meth:`project_analysis`.

        Args:
            file_ids: analyse these files again, before all others.
            path: analyse the files matching this path glob again.

        Returns:
            The flow run id, its Prefect UI URL and the deployment name.

        Raises:
            HelioPuddleError: ``422`` if the project does not set
                ``file_analysis``, ``503`` if Prefect is down.
        """
        body = AnalysisRunRequest(
            kind="analysis", file_ids=None if file_ids is None else list(file_ids), path=path
        )
        response = self._request(
            "POST",
            f"/projects/{self._project()}/runs",
            json=body.model_dump(exclude_none=True),
        )
        return RunInfo.model_validate(response.json())
