"""File analysis: what is in the files, and where it has gaps or bad data (CLI-20)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from urllib.parse import quote

from heliopuddle.client._files import FilesMixin
from heliopuddle.server.schemas import (
    AnalysisRow,
    AnalysisRows,
    AnalysisRowsUpdate,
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
        self,
        project: str | None = None,
        *,
        data_from: date | None = None,
        data_to: date | None = None,
        all_time: bool = False,
        status_only: bool = False,
    ) -> ProjectAnalysis:
        """Return how file analysis stands in a project (``GET /projects/{p}/analysis``).

        Without a period, the figures are of the last 90 days, or, if they have
        no data, of the 90 days up to the latest that has.

        Args:
            project: the project; defaults to the client's project.
            data_from: the first day of data to include.
            data_to: the last day of data to include.
            all_time: include every file, whenever its data is from.
            status_only: only what it is doing, which is quicker: the totals and
                groups are left empty.

        Raises:
            NotFoundError: if the project is unknown or not readable.
        """
        params = {
            "data_from": data_from.isoformat() if data_from else None,
            "data_to": data_to.isoformat() if data_to else None,
            "all_time": "true" if all_time else None,
            "status_only": "true" if status_only else None,
        }
        response = self._request(
            "GET",
            f"/projects/{self._named(project)}/analysis",
            params={k: v for k, v in params.items() if v is not None},
        )
        return ProjectAnalysis.model_validate(response.json())

    def _named(self, project: str | None) -> str:
        return self._project() if project is None else quote(project, safe="")

    def analysis_rows(self, project: str | None = None) -> AnalysisRows:
        """Return the rows people set for the Analysis page (``GET .../analysis/rows``).

        Args:
            project: the project; defaults to the client's project.

        Returns:
            The rows; none if the page shows one per pattern of the config.
        """
        response = self._request("GET", f"/projects/{self._named(project)}/analysis/rows")
        return AnalysisRows.model_validate(response.json())

    def set_analysis_rows(
        self, rows: Sequence[AnalysisRow], project: str | None = None
    ) -> AnalysisRows:
        """Set the rows of the Analysis page, for everyone (``PUT .../analysis/rows``).

        This changes what is shown, not which files are analysed or how.

        Args:
            rows: the rows in order, each with a name and path globs; none goes back
                to one row per pattern of the config.
            project: the project; defaults to the client's project.

        Raises:
            HelioPuddleError: ``403`` without the operator role.
        """
        body = AnalysisRowsUpdate(rows=list(rows))
        response = self._request(
            "PUT",
            f"/projects/{self._named(project)}/analysis/rows",
            json=body.model_dump(mode="json"),
        )
        return AnalysisRows.model_validate(response.json())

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
