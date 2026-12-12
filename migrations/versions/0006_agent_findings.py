from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("agent_summary", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.create_table(
        "finding_evidence",
        sa.Column("finding_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("hypothesis", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=True),
        sa.Column("selected", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("verdict_reason", sa.Text(), nullable=True),
        sa.Column("failure", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("cited_evidence", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("repro_test", sa.Text(), nullable=True),
        sa.Column("verify_output", sa.Text(), nullable=True),
        sa.Column("verify_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("rank IS NULL OR rank >= 1", name=op.f("ck_finding_evidence_rank_positive")),
        sa.CheckConstraint("verify_attempts >= 0", name=op.f("ck_finding_evidence_attempts_non_negative")),
        sa.ForeignKeyConstraint(
            ["finding_id"],
            ["findings.id"],
            name=op.f("fk_finding_evidence_finding_id_findings"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["runs.id"], name=op.f("fk_finding_evidence_run_id_runs"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("finding_id", name=op.f("pk_finding_evidence")),
    )
    op.create_index("ix_finding_evidence_run_id", "finding_evidence", ["run_id"])


def downgrade() -> None:
    op.drop_index("ix_finding_evidence_run_id", table_name="finding_evidence")
    op.drop_table("finding_evidence")
    op.drop_column("runs", "agent_summary")
