"""The Analysis page (``/projects/{project}/analysis``) and a file's analysis card (UI-18)."""

from heliopuddle.server.ui.pages.analysis import routes, rows

router = routes.router
router.include_router(rows.router)

__all__ = ["router"]
