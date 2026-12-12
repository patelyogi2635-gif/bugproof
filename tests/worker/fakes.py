from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path

from app.core.config import Settings
from app.runs.model import RunRecord
from app.sandbox.model import SandboxReport, SandboxSession

ReportFn = Callable[[RunRecord, Path, Settings], Awaitable[SandboxReport]]


def as_session(report_fn: ReportFn) -> Callable[[RunRecord, Path, Settings], AbstractAsyncContextManager]:
    """Turn a fake baseline function into the session opener the pipeline expects.

    The session is never live, so the agent (when given) skips with the session's reason.

    Args:
        report_fn: Fake baseline returning a report.

    Returns:
        A sandbox opener.
    """

    def opener(run: RunRecord, workspace: Path, settings: Settings) -> AbstractAsyncContextManager[SandboxSession]:
        @asynccontextmanager
        async def session() -> AsyncIterator[SandboxSession]:
            report = await report_fn(run, workspace, settings)
            yield SandboxSession(
                name=report.container, report=report, image_id=report.image_id, unusable_reason="fake_session"
            )

        return session()

    return opener
