import asyncio
from typing import Annotated

from fastapi import APIRouter, Query, Response, status

from app.auth.routers import OwnedRunId
from app.core.config import SettingsDep
from app.core.db import EngineDep
from app.report.controller import get_run_report, render_report_markdown
from app.report.model import ReportFormat, RunReport

router = APIRouter()
MARKDOWN_MEDIA_TYPE = "text/markdown; charset=utf-8"


@router.get(
    "/{run_id}/report",
    response_model=RunReport,
    responses={
        status.HTTP_200_OK: {
            "content": {"text/markdown": {}},
            "description": "The report as JSON, or as Markdown with `format=markdown`.",
        }
    },
)
async def get_run_report_endpoint(
    run_id: OwnedRunId,
    engine: EngineDep,
    settings: SettingsDep,
    report_format: Annotated[ReportFormat, Query(alias="format", description="`json` or `markdown`.")] = (
        ReportFormat.JSON
    ),
) -> RunReport | Response:
    """Get the report of a finished run: confirmed and fixed bugs with their evidence, failing test and patch,
    confirmed bugs without a fix, rejected hypotheses and unverified suggestions. 409 until the run is done."""
    report = await get_run_report(engine, run_id, settings)
    if report_format == ReportFormat.JSON:
        return report
    text = await asyncio.to_thread(render_report_markdown, report, settings)
    return Response(content=text, media_type=MARKDOWN_MEDIA_TYPE)
