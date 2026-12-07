from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SEVERITIES = "'high', 'medium', 'low'"
NUMBER_EXISTING_ROWS = """
UPDATE findings AS f SET seq = numbered.n
FROM (SELECT id, row_number() OVER (PARTITION BY run_id ORDER BY created_at, id) AS n FROM findings) AS numbered
WHERE f.id = numbered.id
"""


def upgrade() -> None:
    op.add_column("runs", sa.Column("scan_summary", postgresql.JSONB(), nullable=True))
    op.add_column("findings", sa.Column("seq", sa.Integer(), nullable=True))
    op.add_column("findings", sa.Column("tool", sa.Text(), nullable=True))
    op.add_column("findings", sa.Column("rule_id", sa.Text(), nullable=True))
    op.add_column("findings", sa.Column("severity", sa.Text(), nullable=True))
    op.add_column("findings", sa.Column("fingerprint", sa.Text(), nullable=True))
    op.execute(NUMBER_EXISTING_ROWS)
    op.execute("UPDATE findings SET severity = 'medium' WHERE severity IS NULL")
    op.alter_column("findings", "seq", nullable=False)
    op.alter_column("findings", "severity", nullable=False)
    op.create_check_constraint(op.f("ck_findings_severity_valid"), "findings", f"severity IN ({SEVERITIES})")
    op.create_check_constraint(op.f("ck_findings_seq_positive"), "findings", "seq >= 1")
    op.create_unique_constraint(op.f("uq_findings_run_id_seq"), "findings", ["run_id", "seq"])
    op.create_unique_constraint(op.f("uq_findings_run_id_fingerprint"), "findings", ["run_id", "fingerprint"])
    op.drop_index("ix_findings_run_id", table_name="findings")


def downgrade() -> None:
    op.create_index("ix_findings_run_id", "findings", ["run_id"])
    op.drop_constraint(op.f("uq_findings_run_id_fingerprint"), "findings", type_="unique")
    op.drop_constraint(op.f("uq_findings_run_id_seq"), "findings", type_="unique")
    op.drop_constraint(op.f("ck_findings_seq_positive"), "findings", type_="check")
    op.drop_constraint(op.f("ck_findings_severity_valid"), "findings", type_="check")
    op.drop_column("findings", "fingerprint")
    op.drop_column("findings", "severity")
    op.drop_column("findings", "rule_id")
    op.drop_column("findings", "tool")
    op.drop_column("findings", "seq")
    op.drop_column("runs", "scan_summary")
