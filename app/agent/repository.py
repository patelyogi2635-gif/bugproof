from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Table,
    Text,
    Uuid,
    func,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.agent.model import AgentSummary, BugHypothesis, HypothesisRecord, RejectReason, Verdict
from app.core.db import metadata
from app.runs.model import FindingOut, FindingSource, FindingStatus
from app.runs.repository import findings, runs

finding_evidence = Table(
    "finding_evidence",
    metadata,
    Column("finding_id", Uuid, ForeignKey("findings.id", ondelete="CASCADE"), primary_key=True),
    Column("run_id", Uuid, ForeignKey("runs.id", ondelete="CASCADE"), nullable=False),
    Column("hypothesis", JSONB, nullable=False),
    Column("rank", Integer),
    Column("selected", Boolean, nullable=False, server_default=text("false")),
    Column("verdict_reason", Text),
    Column("failure", JSONB),
    Column("cited_evidence", JSONB),
    Column("repro_test", Text),
    Column("verify_output", Text),
    Column("verify_attempts", Integer, nullable=False, server_default=text("0")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("rank IS NULL OR rank >= 1", name="rank_positive"),
    CheckConstraint("verify_attempts >= 0", name="attempts_non_negative"),
    Index("ix_finding_evidence_run_id", "run_id"),
)


async def store_agent_summary(conn: AsyncConnection, run_id: UUID, summary: AgentSummary) -> None:
    """Store the agent summary on the run.

    Args:
        conn: Connection inside an open transaction, after ``hold_run_lease``.
        run_id: Run ID.
        summary: Summary.
    """
    await conn.execute(update(runs).where(runs.c.id == run_id).values(agent_summary=summary.model_dump(mode="json")))


def hypothesis_details(record: HypothesisRecord) -> dict[str, Any]:
    """Small details for the finding row; the full hypothesis lives in ``finding_evidence``.

    Args:
        record: Hypothesis record.

    Returns:
        Function, expected and predicted behavior, rank and selection.
    """
    hypothesis = record.hypothesis
    return {
        "function": hypothesis.function,
        "expected": hypothesis.expected,
        "predicted_actual": hypothesis.predicted_actual.model_dump(mode="json"),
        "rank": record.rank,
        "selected": record.selected,
    }


async def store_hypotheses(
    conn: AsyncConnection, run_id: UUID, records: list[HypothesisRecord], summary: AgentSummary
) -> dict[str, int]:
    """Store hypotheses as unverified agent findings after every finding stored so far, plus the summary.

    A hypothesis whose fingerprint is already stored keeps its row (a repeat after a retry).

    Args:
        conn: Connection inside an open transaction, after ``hold_run_lease``.
        run_id: Run ID.
        records: Hypotheses, ranked and selected.
        summary: Summary with phase ``verify``.

    Returns:
        ``seq`` per fingerprint.
    """
    await store_agent_summary(conn, run_id, summary)
    if not records:
        return {}
    start = (
        await conn.execute(select(func.coalesce(func.max(findings.c.seq), 0)).where(findings.c.run_id == run_id))
    ).scalar_one()
    rows = [
        {
            "id": uuid4(),
            "run_id": run_id,
            "seq": start + offset,
            "source": FindingSource.AGENT.value,
            "status": FindingStatus.UNVERIFIED.value,
            "tool": None,
            "rule_id": None,
            "severity": record.hypothesis.severity.value,
            "file_path": record.hypothesis.file,
            "line": record.hypothesis.line,
            "title": record.hypothesis.claim,
            "fingerprint": record.fingerprint,
            "details": hypothesis_details(record),
        }
        for offset, record in enumerate(records, start=1)
    ]
    inserted = await conn.execute(
        pg_insert(findings).values(rows).on_conflict_do_nothing().returning(findings.c.id, findings.c.fingerprint)
    )
    new_ids = {row.fingerprint: row.id for row in inserted}
    by_fingerprint = {record.fingerprint: record for record in records}
    evidence_rows = [
        {
            "finding_id": finding_id,
            "run_id": run_id,
            "hypothesis": by_fingerprint[fingerprint].hypothesis.model_dump(mode="json"),
            "rank": by_fingerprint[fingerprint].rank,
            "selected": by_fingerprint[fingerprint].selected,
        }
        for fingerprint, finding_id in new_ids.items()
    ]
    if evidence_rows:
        await conn.execute(insert(finding_evidence).values(evidence_rows))
    stored = await conn.execute(
        select(findings.c.fingerprint, findings.c.seq).where(
            findings.c.run_id == run_id, findings.c.fingerprint.in_(list(by_fingerprint))
        )
    )
    return {row.fingerprint: row.seq for row in stored}


async def store_verdict(conn: AsyncConnection, run_id: UUID, verdict: Verdict) -> None:
    """Store one verification verdict: the finding's status and its evidence (repro test, capped output).

    Args:
        conn: Connection inside an open transaction, after ``hold_run_lease``.
        run_id: Run ID.
        verdict: Verdict.
    """
    finding_id = (
        await conn.execute(
            update(findings)
            .where(findings.c.run_id == run_id, findings.c.seq == verdict.seq)
            .values(status=verdict.status.value)
            .returning(findings.c.id)
        )
    ).scalar_one_or_none()
    if finding_id is None:
        return
    await conn.execute(
        update(finding_evidence)
        .where(finding_evidence.c.finding_id == finding_id)
        .values(
            verdict_reason=verdict.reason.value if verdict.reason else None,
            failure=verdict.failure.model_dump(mode="json") if verdict.failure else None,
            cited_evidence=[item.model_dump(mode="json") for item in verdict.evidence],
            repro_test=verdict.repro_test,
            verify_output=verdict.verify_output,
            verify_attempts=verdict.attempts,
            updated_at=func.now(),
        )
    )


async def load_agent_progress(
    conn: AsyncConnection, run_id: UUID
) -> tuple[AgentSummary | None, list[HypothesisRecord]]:
    """Load what earlier attempts of a run stored, so a retried attempt resumes instead of starting over.

    Args:
        conn: Open connection.
        run_id: Run ID.

    Returns:
        The stored summary (None before the first checkpoint) and the stored hypotheses in ``seq`` order.
    """
    summary_json = (await conn.execute(select(runs.c.agent_summary).where(runs.c.id == run_id))).scalar_one_or_none()
    query = (
        select(
            findings.c.seq,
            findings.c.status,
            findings.c.fingerprint,
            finding_evidence.c.hypothesis,
            finding_evidence.c.rank,
            finding_evidence.c.selected,
            finding_evidence.c.verdict_reason,
        )
        .join(finding_evidence, finding_evidence.c.finding_id == findings.c.id)
        .where(findings.c.run_id == run_id, findings.c.source == FindingSource.AGENT.value)
        .order_by(findings.c.seq)
    )
    records = [
        HypothesisRecord(
            hypothesis=BugHypothesis.model_validate(row.hypothesis),
            fingerprint=row.fingerprint,
            seq=row.seq,
            rank=row.rank,
            selected=row.selected,
            status=FindingStatus(row.status),
            reason=RejectReason(row.verdict_reason) if row.verdict_reason else None,
        )
        for row in (await conn.execute(query))
    ]
    summary = AgentSummary.model_validate(summary_json) if summary_json is not None else None
    return summary, records


async def get_finding_with_evidence(
    conn: AsyncConnection, run_id: UUID, seq: int
) -> tuple[FindingOut, dict[str, Any] | None] | None:
    """Load one finding and, for agent findings, its evidence row.

    Args:
        conn: Open connection.
        run_id: Run ID.
        seq: Finding ``seq``.

    Returns:
        The finding and its evidence columns (None for scanner findings), or None when there is no such finding.
    """
    row = (
        (await conn.execute(select(findings).where(findings.c.run_id == run_id, findings.c.seq == seq)))
        .mappings()
        .first()
    )
    if row is None:
        return None
    evidence = (
        (await conn.execute(select(finding_evidence).where(finding_evidence.c.finding_id == row["id"])))
        .mappings()
        .first()
    )
    return FindingOut.model_validate(dict(row)), dict(evidence) if evidence else None
