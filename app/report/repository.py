from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.agent.repository import finding_evidence, finding_fixes
from app.report.model import ReportRow
from app.runs.repository import findings


async def load_report_rows(conn: AsyncConnection, run_id: UUID) -> list[ReportRow]:
    """Load every finding of a run with its verification and fix records, in ``seq`` order.

    Scanner findings are capped at ``scan_max_findings`` when stored and the agent adds at most
    ``agent_max_hypotheses``, so the list stays small.

    Args:
        conn: Open connection.
        run_id: Run ID.

    Returns:
        One row per finding; evidence and fix fields are None where there is no record.
    """
    query = (
        select(
            findings.c.seq,
            findings.c.source,
            findings.c.status,
            findings.c.tool,
            findings.c.rule_id,
            findings.c.severity,
            findings.c.file_path,
            findings.c.line,
            findings.c.title,
            finding_evidence.c.hypothesis,
            finding_evidence.c.selected,
            finding_evidence.c.rank,
            finding_evidence.c.verdict_reason,
            finding_evidence.c.failure,
            finding_evidence.c.cited_evidence,
            finding_evidence.c.repro_test,
            finding_evidence.c.verify_output,
            finding_evidence.c.verify_attempts,
            finding_fixes.c.status.label("fix_status"),
            finding_fixes.c.reason.label("fix_reason"),
            finding_fixes.c.attempts.label("fix_attempts"),
            finding_fixes.c.diff.label("fix_diff"),
            finding_fixes.c.rationale.label("fix_rationale"),
            finding_fixes.c.suite.label("fix_suite"),
            finding_fixes.c.warnings.label("fix_warnings"),
            finding_fixes.c.output.label("fix_output"),
        )
        .outerjoin(finding_evidence, finding_evidence.c.finding_id == findings.c.id)
        .outerjoin(finding_fixes, finding_fixes.c.finding_id == findings.c.id)
        .where(findings.c.run_id == run_id)
        .order_by(findings.c.seq)
    )
    rows: list[ReportRow] = []
    for row in await conn.execute(query):
        fix = (
            {
                "status": row.fix_status,
                "reason": row.fix_reason,
                "attempts": row.fix_attempts,
                "diff": row.fix_diff,
                "rationale": row.fix_rationale,
                "suite": row.fix_suite,
                "warnings": row.fix_warnings,
                "output": row.fix_output,
            }
            if row.fix_status is not None
            else None
        )
        rows.append(
            ReportRow(
                seq=row.seq,
                source=row.source,
                status=row.status,
                tool=row.tool,
                rule_id=row.rule_id,
                severity=row.severity,
                file_path=row.file_path,
                line=row.line,
                title=row.title,
                hypothesis=row.hypothesis,
                selected=row.selected,
                rank=row.rank,
                verdict_reason=row.verdict_reason,
                failure=row.failure,
                cited_evidence=row.cited_evidence,
                repro_test=row.repro_test,
                verify_output=row.verify_output,
                verify_attempts=row.verify_attempts or 0,
                fix=fix,
            )
        )
    return rows
